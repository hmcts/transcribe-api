"""Migration 0032 (DIAAT-554, D30): the ``hearing_workspace`` table.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite (the Postgres chain, to head
and back, is tests/unit/test_migrations.py's, and the last test here, which needs TEST_POSTGRES_URL): the table as
the model declares it, its key and the cascading foreign key, the defaults of the three counts, that no existing
table is touched, and the downgrade.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain.models_recording import HearingWorkspace

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0032_hearing_workspace.py"

COLUMNS = {
    "hearing_id",
    "transcript",
    "form_data",
    "revision",
    "notes_words",
    "notes_sections",
    "has_content",
    "created_datetime",
    "updated_datetime",
    "updated_by",
}


def _load():
    spec = importlib.util.spec_from_file_location("migration_hearing_workspace", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    """The hearing table as 0031 left it (its key is all that matters here), with SQLite enforcing foreign keys as
    Postgres does."""
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _foreign_keys_on(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE hearing (id CHAR(32) NOT NULL PRIMARY KEY, durable BOOLEAN)"))
        connection.execute(text("INSERT INTO hearing (id, durable) VALUES ('h1', 0), ('h2', 0)"))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _insert(connection, hearing_id: str = "h1", **columns) -> None:
    values = {
        "hearing_id": hearing_id,
        "transcript": "{}",
        "form_data": "{}",
        "revision": 0,
        "created_datetime": "2026-12-19 09:00:00",
        "updated_datetime": "2026-12-19 09:00:00",
        "updated_by": "u1",
        **columns,
    }
    connection.execute(
        text(f"INSERT INTO hearing_workspace ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"),
        values,
    )


def test_it_follows_0031():
    module = _load()
    assert (module.revision, module.down_revision) == ("0032", "0031")


def test_upgrade_creates_the_table_the_model_declares(connection):
    _run(connection, "upgrade")

    columns = {c["name"]: c for c in inspect(connection).get_columns("hearing_workspace")}
    declared = HearingWorkspace.__table__.columns
    assert set(columns) == COLUMNS == set(declared.keys())
    assert {name: column["nullable"] for name, column in columns.items()} == {
        name: column.nullable for name, column in declared.items()
    }
    assert not any(columns[name]["nullable"] for name in COLUMNS)  # every column is required
    assert inspect(connection).get_pk_constraint("hearing_workspace")["constrained_columns"] == ["hearing_id"]
    assert inspect(connection).get_indexes("hearing_workspace") == []  # no index beyond the key


def test_the_model_stores_the_timestamps_with_a_time_zone():
    table = HearingWorkspace.__table__
    assert table.c.created_datetime.type.timezone is True
    assert table.c.updated_datetime.type.timezone is True


def test_the_foreign_key_cascades_and_a_workspace_needs_its_hearing(connection):
    _run(connection, "upgrade")
    (foreign_key,) = inspect(connection).get_foreign_keys("hearing_workspace")
    assert (foreign_key["referred_table"], foreign_key["constrained_columns"]) == ("hearing", ["hearing_id"])
    assert foreign_key["options"].get("ondelete") == "CASCADE"
    (declared,) = HearingWorkspace.__table__.c.hearing_id.foreign_keys
    assert (declared.column.table.name, declared.ondelete) == ("hearing", "CASCADE")

    with pytest.raises(IntegrityError):
        _insert(connection, "nobody")
    _insert(connection, "h1")
    _insert(connection, "h2")
    connection.execute(text("DELETE FROM hearing WHERE id = 'h1'"))

    assert connection.execute(text("SELECT hearing_id FROM hearing_workspace")).all() == [("h2",)]


def test_there_is_one_workspace_per_hearing(connection):
    _run(connection, "upgrade")
    _insert(connection, "h1")

    with pytest.raises(IntegrityError):
        _insert(connection, "h1")


def test_the_counts_default_to_nothing_and_the_bodies_are_required(connection):
    _run(connection, "upgrade")

    _insert(connection)

    assert connection.execute(
        text("SELECT notes_words, notes_sections, has_content, revision FROM hearing_workspace")
    ).one() == (0, 0, 0, 0)
    for missing in ("transcript", "form_data", "revision", "updated_by", "created_datetime", "updated_datetime"):
        with pytest.raises(IntegrityError):
            _insert(connection, "h2", **{missing: None})


def test_upgrade_touches_no_existing_table(connection):
    _run(connection, "upgrade")

    assert {c["name"] for c in inspect(connection).get_columns("hearing")} == {"id", "durable"}
    assert connection.execute(text("SELECT id, durable FROM hearing ORDER BY id")).all() == [("h1", 0), ("h2", 0)]
    assert inspect(connection).get_foreign_keys("hearing") == []


def test_downgrade_drops_the_table_and_keeps_the_hearings(connection):
    _run(connection, "upgrade")
    _insert(connection)

    _run(connection, "downgrade")

    assert "hearing_workspace" not in inspect(connection).get_table_names()
    assert connection.execute(text("SELECT id FROM hearing ORDER BY id")).all() == [("h1",), ("h2",)]


def test_it_can_be_applied_again_after_a_downgrade(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    _run(connection, "upgrade")

    assert {c["name"] for c in inspect(connection).get_columns("hearing_workspace")} == COLUMNS


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)")
def test_on_postgres_the_chain_goes_to_0032_and_back_and_a_hearing_delete_takes_its_workspace():
    """The real chain on PostgreSQL: 0032 creates the table with its types, defaults and cascading key; a workspace goes
    with its hearing; the downgrade drops the table and keeps the hearing."""
    from alembic import command
    from transcribe_api.runtime import migrations

    engine = create_engine(os.environ["TEST_POSTGRES_URL"])
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))

    def migrate(step, revision):
        with engine.begin() as connection:
            config = migrations.alembic_config()
            config.attributes["connection"] = connection
            step(config, revision)

    try:
        migrate(command.upgrade, "0032")
        inspector = inspect(engine)
        columns = {c["name"]: c for c in inspector.get_columns("hearing_workspace")}
        assert set(columns) == COLUMNS
        assert (
            str(columns["transcript"]["type"]).upper() == "JSONB"
            and str(columns["form_data"]["type"]).upper() == "JSONB"
        )
        assert (
            columns["created_datetime"]["type"].timezone is True
            and columns["updated_datetime"]["type"].timezone is True
        )
        assert not any(c["nullable"] for c in columns.values())
        (foreign_key,) = inspector.get_foreign_keys("hearing_workspace")
        assert (foreign_key["referred_table"], foreign_key["options"].get("ondelete")) == ("hearing", "CASCADE")
        with engine.begin() as connection:
            hearing_id = connection.execute(
                text("INSERT INTO hearing (id, created_datetime) VALUES (gen_random_uuid(), now()) RETURNING id")
            ).scalar_one()
            connection.execute(
                text(
                    "INSERT INTO hearing_workspace (hearing_id, transcript, form_data, revision, created_datetime,"
                    " updated_datetime, updated_by) VALUES (:h, '{}', '{\"notes\": \"x\"}', 0, now(), now(), gen_random_uuid())"
                ),
                {"h": hearing_id},
            )
            assert connection.execute(
                text("SELECT notes_words, notes_sections, has_content, form_data->>'notes' FROM hearing_workspace")
            ).one() == (0, 0, False, "x")
            connection.execute(text("DELETE FROM hearing WHERE id = :h"), {"h": hearing_id})
            assert connection.execute(text("SELECT count(*) FROM hearing_workspace")).scalar_one() == 0
        migrate(command.downgrade, "0031")
        assert "hearing_workspace" not in inspect(engine).get_table_names()
        assert "hearing" in inspect(engine).get_table_names()
    finally:
        engine.dispose()

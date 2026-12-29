"""Migration 0031 (DIAAT-554, D2, D20): ``transcription.hearing_id`` and ``transcription.reference_key``.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite (the Postgres chain, to
head and back, is tests/unit/test_migrations.py's and needs TEST_POSTGRES_URL): the two columns and their
nullability, the foreign key (ON DELETE SET NULL: a hearing deleted never deletes a dictation), the indexes, that
a dictation that exists keeps its data and is linked to nothing (D2: nothing is linked automatically), that the
previous release can still insert one, that the downgrade drops exactly what was added, and that the model
declares what the migration creates.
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

from transcribe_api.domain.models_dictation import Transcription

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0031_dictation_hearing_link.py"

BEFORE = {"id", "created_datetime", "updated_datetime", "user_id", "jurisdiction_id", "title"}
ADDED = {"hearing_id", "reference_key"}
INDEXES = {
    "ix_transcription_hearing_id": (["hearing_id"], False),
    "ix_transcription_reference_key": (["user_id", "jurisdiction_id", "reference_key"], False),
}


def _load():
    spec = importlib.util.spec_from_file_location("migration_dictation_hearing_link", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    """The transcription table as 0030 left it (its columns that matter here), a hearing table, and two dictations,
    with SQLite enforcing foreign keys as Postgres does."""
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _foreign_keys_on(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE hearing (id CHAR(32) NOT NULL PRIMARY KEY)"))
        connection.execute(
            text(
                "CREATE TABLE transcription (id CHAR(32) NOT NULL PRIMARY KEY, created_datetime DATETIME NOT NULL,"
                " updated_datetime DATETIME, user_id CHAR(32), jurisdiction_id CHAR(32), title VARCHAR)"
            )
        )
        connection.execute(text("CREATE INDEX ix_transcription_user_id ON transcription (user_id)"))
        for transcription_id, title in (("a", "Decision: PA/1"), ("b", None)):
            connection.execute(
                text(
                    "INSERT INTO transcription (id, created_datetime, user_id, jurisdiction_id, title)"
                    " VALUES (:id, '2026-07-01 09:00:00', 'u1', 'j1', :title)"
                ),
                {"id": transcription_id, "title": title},
            )
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _indexes(connection):
    return {i["name"]: (i["column_names"], bool(i["unique"])) for i in inspect(connection).get_indexes("transcription")}


def test_it_follows_0030():
    module = _load()
    assert (module.revision, module.down_revision) == ("0031", "0030")


def test_upgrade_adds_two_nullable_columns(connection):
    _run(connection, "upgrade")

    columns = {c["name"]: c for c in inspect(connection).get_columns("transcription")}
    assert set(columns) == BEFORE | ADDED
    assert columns["hearing_id"]["nullable"] and columns["reference_key"]["nullable"]
    assert columns["hearing_id"]["default"] is None and columns["reference_key"]["default"] is None
    assert columns["reference_key"]["type"].length == 200


def test_upgrade_adds_the_indexes_and_keeps_the_old_one(connection):
    _run(connection, "upgrade")

    assert _indexes(connection) == {**INDEXES, "ix_transcription_user_id": (["user_id"], False)}


def test_the_foreign_key_unlinks_and_never_deletes_a_dictation(connection):
    _run(connection, "upgrade")
    (foreign_key,) = inspect(connection).get_foreign_keys("transcription")
    assert foreign_key["referred_table"] == "hearing"
    assert foreign_key["constrained_columns"] == ["hearing_id"]
    assert foreign_key["options"].get("ondelete") == "SET NULL"
    connection.execute(text("INSERT INTO hearing (id) VALUES ('h1')"))
    connection.execute(text("UPDATE transcription SET hearing_id = 'h1' WHERE id = 'a'"))

    connection.execute(text("DELETE FROM hearing WHERE id = 'h1'"))

    assert connection.execute(text("SELECT id, hearing_id FROM transcription ORDER BY id")).all() == [
        ("a", None),
        ("b", None),
    ]


def test_a_dictation_cannot_be_linked_to_a_hearing_that_does_not_exist(connection):
    _run(connection, "upgrade")

    with pytest.raises(IntegrityError):
        connection.execute(text("UPDATE transcription SET hearing_id = 'nobody' WHERE id = 'a'"))


def test_a_dictation_that_exists_keeps_its_data_and_is_linked_to_nothing(connection):
    _run(connection, "upgrade")

    rows = connection.execute(
        text("SELECT id, title, user_id, jurisdiction_id, hearing_id, reference_key FROM transcription ORDER BY id")
    ).all()
    assert rows == [("a", "Decision: PA/1", "u1", "j1", None, None), ("b", None, "u1", "j1", None, None)]


def test_the_previous_release_can_still_insert_a_dictation(connection):
    _run(connection, "upgrade")

    connection.execute(
        text(
            "INSERT INTO transcription (id, created_datetime, user_id, jurisdiction_id, title)"
            " VALUES ('c', '2026-09-01 09:00:00', 'u1', 'j1', 'Decision: PA/2')"
        )
    )
    assert connection.execute(text("SELECT hearing_id, reference_key FROM transcription WHERE id = 'c'")).one() == (
        None,
        None,
    )


def test_downgrade_removes_exactly_what_was_added_and_keeps_the_dictations(connection):
    _run(connection, "upgrade")

    _run(connection, "downgrade")

    assert {c["name"] for c in inspect(connection).get_columns("transcription")} == BEFORE
    assert set(_indexes(connection)) == {"ix_transcription_user_id"}
    assert inspect(connection).get_foreign_keys("transcription") == []
    assert connection.execute(text("SELECT id, title FROM transcription ORDER BY id")).all() == [
        ("a", "Decision: PA/1"),
        ("b", None),
    ]


def test_it_can_be_applied_again_after_a_downgrade(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    _run(connection, "upgrade")

    assert {c["name"] for c in inspect(connection).get_columns("transcription")} == BEFORE | ADDED
    assert set(_indexes(connection)) == set(INDEXES) | {"ix_transcription_user_id"}


def test_the_model_declares_what_the_migration_creates(connection):
    _run(connection, "upgrade")
    migrated = {c["name"]: c for c in inspect(connection).get_columns("transcription")}

    table = Transcription.__table__
    assert ADDED <= {c.name for c in table.columns}
    for name in ADDED:
        assert table.c[name].nullable is migrated[name]["nullable"]
    declared = {i.name: ([c.name for c in i.columns], bool(i.unique)) for i in table.indexes}
    assert {name: declared[name] for name in INDEXES} == INDEXES
    assert table.c.reference_key.type.length == 200
    (foreign_key,) = table.c.hearing_id.foreign_keys
    assert (foreign_key.column.table.name, foreign_key.ondelete) == ("hearing", "SET NULL")
    assert foreign_key.name == _load().FOREIGN_KEY


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)")
def test_on_postgres_the_chain_goes_to_0031_and_back_and_the_link_survives_a_hearing_delete():
    """The real chain on PostgreSQL: 0031 adds the columns, the key and the indexes; deleting a hearing sets
    the dictation's ``hearing_id`` NULL and keeps the row; the downgrade drops them and keeps the dictation."""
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
        migrate(command.upgrade, "0030")
        with engine.begin() as connection:
            user_id = connection.execute(
                text(
                    'INSERT INTO "user" (id, created_datetime, email, azure_user_id, has_completed_onboarding)'
                    " VALUES (gen_random_uuid(), now(), 'judge@example.test', 'oid', true) RETURNING id"
                )
            ).scalar_one()
            connection.execute(
                text(
                    "INSERT INTO transcription (id, created_datetime, user_id, title)"
                    " VALUES (gen_random_uuid(), now(), :user, 'Decision: PA/1')"
                ),
                {"user": user_id},
            )
        migrate(command.upgrade, "0031")
        inspector = inspect(engine)
        columns = {c["name"]: c for c in inspector.get_columns("transcription")}
        assert columns["hearing_id"]["nullable"] and columns["reference_key"]["nullable"]
        assert {"ix_transcription_hearing_id", "ix_transcription_reference_key"} <= {
            i["name"] for i in inspector.get_indexes("transcription")
        }
        (foreign_key,) = [
            f for f in inspector.get_foreign_keys("transcription") if f["constrained_columns"] == ["hearing_id"]
        ]
        assert (foreign_key["referred_table"], foreign_key["options"].get("ondelete")) == ("hearing", "SET NULL")
        with engine.begin() as connection:
            assert connection.execute(text("SELECT hearing_id, reference_key FROM transcription")).one() == (
                None,
                None,
            )  # D2
            hearing_id = connection.execute(
                text("INSERT INTO hearing (id, created_datetime) VALUES (gen_random_uuid(), now()) RETURNING id")
            ).scalar_one()
            connection.execute(text("UPDATE transcription SET hearing_id = :h"), {"h": hearing_id})
            connection.execute(text("DELETE FROM hearing WHERE id = :h"), {"h": hearing_id})
            assert connection.execute(text("SELECT hearing_id, title FROM transcription")).one() == (
                None,
                "Decision: PA/1",
            )
        migrate(command.downgrade, "0030")
        inspector = inspect(engine)
        assert {c["name"] for c in inspector.get_columns("transcription")}.isdisjoint(ADDED)
        assert not {"ix_transcription_hearing_id", "ix_transcription_reference_key"} & {
            i["name"] for i in inspector.get_indexes("transcription")
        }
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM transcription")).scalar_one() == 1
    finally:
        engine.dispose()

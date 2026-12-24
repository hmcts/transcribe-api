"""Migration 0028 (DIAAT-554): the hearing's normalised reference, date, pinned template, durable flag, create
key and last activity.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite (the Postgres
chain, to head and back, is tests/unit/test_migrations.py's and needs TEST_POSTGRES_URL): the columns and
their nullability, the indexes, that a hearing that exists already keeps its data, is not durable and gets
its last activity from its own dates, that the reference key is left for the backfill command, that the
downgrade drops exactly what was added, and that the model declares what the migration creates.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from transcribe_api.domain.models_recording import Hearing

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0028_hearing_records.py"

BEFORE = {"id", "created_datetime", "updated_datetime", "user_id", "jurisdiction_id", "metadata"}
ADDED = {
    "reference_key",
    "hearing_date",
    "template_id",
    "template_revision",
    "durable",
    "create_key",
    "last_activity_at",
}
INDEXES = {
    "ix_hearing_reference_key": (["user_id", "jurisdiction_id", "reference_key"], False),
    "ix_hearing_user_create_key": (["user_id", "create_key"], True),
    "ix_hearing_last_activity": (["user_id", "jurisdiction_id", "last_activity_at"], False),
}


def _load():
    spec = importlib.util.spec_from_file_location("migration_hearing_records", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    """The hearing table as 0019 left it, with one hearing that was updated and one that never was."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE hearing (id CHAR(32) NOT NULL PRIMARY KEY, created_datetime DATETIME NOT NULL,"
                " updated_datetime DATETIME, user_id CHAR(32), jurisdiction_id CHAR(32), metadata JSON)"
            )
        )
        connection.execute(text("CREATE INDEX ix_hearing_user_id ON hearing (user_id)"))
        connection.execute(text("CREATE INDEX ix_hearing_jurisdiction_id ON hearing (jurisdiction_id)"))
        for hearing_id, created, updated in (
            ("a", "2026-07-01 09:00:00", "2026-07-03 10:00:00"),
            ("b", "2026-08-01 09:00:00", None),
        ):
            connection.execute(
                text(
                    "INSERT INTO hearing (id, created_datetime, updated_datetime, user_id, jurisdiction_id, metadata)"
                    " VALUES (:id, :created, :updated, 'u1', 'j1', :metadata)"
                ),
                {
                    "id": hearing_id,
                    "created": created,
                    "updated": updated,
                    "metadata": json.dumps({"case_reference": "PA/1"}),
                },
            )
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _indexes(connection):
    return {i["name"]: (i["column_names"], bool(i["unique"])) for i in inspect(connection).get_indexes("hearing")}


def test_it_follows_0027():
    module = _load()
    assert (module.revision, module.down_revision) == ("0028", "0027")


def test_upgrade_adds_the_columns_nullable_or_defaulted(connection):
    _run(connection, "upgrade")

    columns = {c["name"]: c for c in inspect(connection).get_columns("hearing")}
    assert set(columns) == BEFORE | ADDED
    assert {name for name, column in columns.items() if not column["nullable"]} == {"id", "created_datetime", "durable"}
    assert "false" in str(columns["durable"]["default"]).lower() or str(columns["durable"]["default"]) == "0"
    assert columns["reference_key"]["type"].length == 200
    assert columns["template_revision"]["type"].length == 32
    assert columns["create_key"]["type"].length == 64


def test_upgrade_adds_the_indexes_and_keeps_the_old_ones(connection):
    _run(connection, "upgrade")

    assert _indexes(connection) == {
        **INDEXES,
        "ix_hearing_user_id": (["user_id"], False),
        "ix_hearing_jurisdiction_id": (["jurisdiction_id"], False),
    }


def test_a_hearing_that_exists_keeps_its_data_and_is_not_durable(connection):
    _run(connection, "upgrade")

    rows = connection.execute(
        text(
            "SELECT id, metadata, durable, reference_key, create_key, template_id, hearing_date FROM hearing ORDER BY id"
        )
    ).all()
    assert [(r[0], json.loads(r[1]), bool(r[2]), r[3], r[4], r[5], r[6]) for r in rows] == [
        ("a", {"case_reference": "PA/1"}, False, None, None, None, None),
        ("b", {"case_reference": "PA/1"}, False, None, None, None, None),
    ]


def test_last_activity_starts_as_the_hearings_own_last_change(connection):
    _run(connection, "upgrade")

    rows = connection.execute(text("SELECT id, last_activity_at FROM hearing ORDER BY id")).all()
    assert [(r[0], str(r[1])) for r in rows] == [("a", "2026-07-03 10:00:00"), ("b", "2026-08-01 09:00:00")]


def test_the_previous_release_can_still_insert_a_hearing(connection):
    _run(connection, "upgrade")

    connection.execute(
        text(
            "INSERT INTO hearing (id, created_datetime, user_id, jurisdiction_id, metadata)"
            " VALUES ('c', '2026-09-01 09:00:00', 'u1', 'j1', '{}')"
        )
    )
    assert connection.execute(text("SELECT durable, last_activity_at FROM hearing WHERE id = 'c'")).one() == (0, None)


def test_a_create_key_is_one_hearing_per_user(connection):
    _run(connection, "upgrade")
    insert = text(
        "INSERT INTO hearing (id, created_datetime, user_id, create_key) VALUES (:id, '2026-09-01 09:00:00', :user, :key)"
    )
    connection.execute(insert, {"id": "c", "user": "u1", "key": "k"})
    connection.execute(insert, {"id": "d", "user": "u2", "key": "k"})  # another user may use the same key
    connection.execute(insert, {"id": "e", "user": "u1", "key": None})  # no key: any number
    connection.execute(insert, {"id": "f", "user": "u1", "key": None})
    with pytest.raises(IntegrityError):
        connection.execute(insert, {"id": "g", "user": "u1", "key": "k"})


def test_downgrade_removes_exactly_what_was_added_and_keeps_the_hearings(connection):
    _run(connection, "upgrade")

    _run(connection, "downgrade")

    assert {c["name"] for c in inspect(connection).get_columns("hearing")} == BEFORE
    assert set(_indexes(connection)) == {"ix_hearing_user_id", "ix_hearing_jurisdiction_id"}
    rows = connection.execute(text("SELECT id, metadata FROM hearing ORDER BY id")).all()
    assert [(r[0], json.loads(r[1])) for r in rows] == [
        ("a", {"case_reference": "PA/1"}),
        ("b", {"case_reference": "PA/1"}),
    ]


def test_it_can_be_applied_again_after_a_downgrade(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    _run(connection, "upgrade")

    assert {c["name"] for c in inspect(connection).get_columns("hearing")} == BEFORE | ADDED
    assert connection.execute(text("SELECT count(*) FROM hearing WHERE last_activity_at IS NOT NULL")).scalar_one() == 2


def test_the_model_declares_what_the_migration_creates(connection):
    _run(connection, "upgrade")
    migrated = {c["name"]: c for c in inspect(connection).get_columns("hearing")}

    table = Hearing.__table__
    # ``workspace_revision`` is 0035's (tests/unit/test_migration_0035_workspace_revision.py).
    columns = [c for c in table.columns if c.name != "workspace_revision"]
    assert {c.name for c in columns} == set(migrated)
    assert {c.name for c in columns if not c.nullable} == {n for n, c in migrated.items() if not c["nullable"]}
    declared = {i.name: ([c.name for c in i.columns], bool(i.unique)) for i in table.indexes}
    assert {name: declared[name] for name in INDEXES} == INDEXES
    assert table.c.reference_key.type.length == 200
    assert table.c.template_revision.type.length == 32
    assert table.c.create_key.type.length == 64
    assert not table.c.template_id.foreign_keys  # no foreign key: a deleted template's history keeps the pin usable
    assert table.c.durable.server_default is not None

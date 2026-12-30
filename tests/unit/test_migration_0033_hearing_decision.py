"""Migration 0033 (DIAAT-562, DIAAT-539, D33, D38): the ``hearing_decision`` and ``hearing_decision_version`` tables.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite (the Postgres chain, to head and
back, is tests/unit/test_migrations.py's): the tables as the models declare them, the one decision per hearing, the
cascading foreign keys (a hearing deleted takes its decision and so its versions), the unique version number, that no
existing table is touched, and the downgrade, which drops only the two new tables.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.unit.recording.unit import async_upload_helpers  # noqa: F401 -- stores JSONB as JSON on SQLite
from transcribe_api.domain.models_recording import HearingDecision, HearingDecisionVersion

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0033_hearing_decision.py"

DECISION_COLUMNS = {
    "id",
    "created_datetime",
    "updated_datetime",
    "hearing_id",
    "user_id",
    "jurisdiction_id",
    "template_id",
    "template_revision",
    "status",
    "version",
    "ready_hash",
    "gap_count",
    "edits",
    "quotes",
    "issued_at",
}
VERSION_COLUMNS = {
    "id",
    "decision_id",
    "number",
    "created_datetime",
    "user_id",
    "kind",
    "summary",
    "locked",
    "snapshot",
    "content_hash",
}


def _load():
    spec = importlib.util.spec_from_file_location("migration_hearing_decision", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    """The hearing table as 0032 left it (its key is all that matters here), with SQLite enforcing foreign keys as Postgres
    does."""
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


def _decision(connection, key: str = "d1", hearing_id: str = "h1", **columns) -> None:
    values = {
        "id": key,
        "created_datetime": "2026-12-20 09:00:00",
        "hearing_id": hearing_id,
        "user_id": "u1",
        "jurisdiction_id": "j1",
        "template_id": "t1",
        "template_revision": "rev-1",
        "status": "draft",
        "version": 1,
        "edits": "{}",
        "quotes": "[]",
        **columns,
    }
    connection.execute(
        text(f"INSERT INTO hearing_decision ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"),
        values,
    )


def _version(connection, key: str = "v1", decision_id: str = "d1", number: int = 1, **columns) -> None:
    values = {
        "id": key,
        "decision_id": decision_id,
        "number": number,
        "created_datetime": "2026-12-20 09:00:00",
        "user_id": "u1",
        "kind": "started",
        "summary": "[]",
        "snapshot": "{}",
        "content_hash": "0" * 64,
        **columns,
    }
    connection.execute(
        text(
            f"INSERT INTO hearing_decision_version ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"
        ),
        values,
    )


def test_it_follows_0032():
    module = _load()
    assert (module.revision, module.down_revision) == ("0033", "0032")


def test_upgrade_creates_the_tables_the_models_declare(connection):
    _run(connection, "upgrade")

    for table, model, expected in (
        ("hearing_decision", HearingDecision, DECISION_COLUMNS),
        ("hearing_decision_version", HearingDecisionVersion, VERSION_COLUMNS),
    ):
        columns = {c["name"]: c for c in inspect(connection).get_columns(table)}
        # ``revision`` is 0034's (tests/unit/test_migration_0034_decision_revision.py) and ``ready_workspace_revision``
        # 0036's (tests/unit/test_migration_0036_ready_workspace_revision.py): the model has them, 0033 did not.
        later = {"revision", "ready_workspace_revision"}
        declared = {name: column for name, column in model.__table__.columns.items() if name not in later}
        assert set(columns) == expected == set(declared), table
        assert {name: column["nullable"] for name, column in columns.items()} == {
            name: column.nullable for name, column in declared.items()
        }, table
        assert inspect(connection).get_pk_constraint(table)["constrained_columns"] == ["id"]


def test_the_optional_columns_are_the_ones_the_spec_allows_to_be_null(connection):
    _run(connection, "upgrade")

    nullable = {c["name"] for c in inspect(connection).get_columns("hearing_decision") if c["nullable"]}
    assert nullable == {"updated_datetime", "ready_hash", "gap_count", "issued_at"}
    required = {c["name"] for c in inspect(connection).get_columns("hearing_decision_version") if c["nullable"]}
    assert required == set()


def test_the_timestamps_have_a_time_zone():
    for column in (
        HearingDecision.__table__.c.created_datetime,
        HearingDecision.__table__.c.updated_datetime,
        HearingDecision.__table__.c.issued_at,
        HearingDecisionVersion.__table__.c.created_datetime,
    ):
        assert column.type.timezone is True, column.name


def test_the_foreign_keys_cascade_and_a_decision_needs_its_hearing(connection):
    _run(connection, "upgrade")
    (to_hearing,) = inspect(connection).get_foreign_keys("hearing_decision")
    assert (to_hearing["referred_table"], to_hearing["constrained_columns"]) == ("hearing", ["hearing_id"])
    assert to_hearing["options"].get("ondelete") == "CASCADE"
    (to_decision,) = inspect(connection).get_foreign_keys("hearing_decision_version")
    assert (to_decision["referred_table"], to_decision["constrained_columns"]) == ("hearing_decision", ["decision_id"])
    assert to_decision["options"].get("ondelete") == "CASCADE"
    (declared,) = HearingDecision.__table__.c.hearing_id.foreign_keys
    assert (declared.column.table.name, declared.ondelete) == ("hearing", "CASCADE")
    (declared_version,) = HearingDecisionVersion.__table__.c.decision_id.foreign_keys
    assert (declared_version.column.table.name, declared_version.ondelete) == ("hearing_decision", "CASCADE")

    with pytest.raises(IntegrityError):
        _decision(connection, hearing_id="nobody")
    _decision(connection, "d1", "h1")
    _decision(connection, "d2", "h2")
    _version(connection, "v1", "d1")
    _version(connection, "v2", "d2")
    connection.execute(text("DELETE FROM hearing WHERE id = 'h1'"))

    assert connection.execute(text("SELECT id FROM hearing_decision")).all() == [("d2",)]
    assert connection.execute(text("SELECT id FROM hearing_decision_version")).all() == [("v2",)]


def test_there_is_one_decision_per_hearing_and_one_version_per_number(connection):
    _run(connection, "upgrade")
    _decision(connection, "d1", "h1")
    _version(connection, "v1", "d1", 1)

    with pytest.raises(IntegrityError):
        _decision(connection, "d2", "h1")
    with pytest.raises(IntegrityError):
        _version(connection, "v2", "d1", 1)
    _version(connection, "v3", "d1", 2)


def test_a_version_is_unlocked_unless_it_says_it_is(connection):
    _run(connection, "upgrade")
    _decision(connection)

    _version(connection)

    assert connection.execute(text("SELECT locked FROM hearing_decision_version")).one() == (0,)


def test_the_required_columns_are_required(connection):
    _run(connection, "upgrade")
    _decision(connection)
    for missing in (
        "hearing_id",
        "user_id",
        "jurisdiction_id",
        "template_id",
        "template_revision",
        "status",
        "version",
    ):
        with pytest.raises(IntegrityError):
            _decision(connection, "dx", **{"hearing_id": "h2", missing: None})
    for missing in ("decision_id", "number", "user_id", "kind", "summary", "snapshot", "content_hash"):
        with pytest.raises(IntegrityError):
            _version(connection, "vx", **{"decision_id": "d1", "number": 9, missing: None})


def test_upgrade_touches_no_existing_table(connection):
    before = connection.execute(text("SELECT id, durable FROM hearing ORDER BY id")).all()

    _run(connection, "upgrade")

    assert connection.execute(text("SELECT id, durable FROM hearing ORDER BY id")).all() == before
    assert {c["name"] for c in inspect(connection).get_columns("hearing")} == {"id", "durable"}
    assert set(inspect(connection).get_table_names()) == {"hearing", "hearing_decision", "hearing_decision_version"}


def test_downgrade_drops_only_the_two_new_tables(connection):
    _run(connection, "upgrade")
    _decision(connection)
    _version(connection)

    _run(connection, "downgrade")

    assert set(inspect(connection).get_table_names()) == {"hearing"}
    assert connection.execute(text("SELECT count(*) FROM hearing")).scalar() == 2

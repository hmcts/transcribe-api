"""Migration 0030 (DIAAT-555, D1 (2)): ``audit_log.active_roles``, the set of roles that applied to an action.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is part of every
run (the Postgres chain, to head and back, is tests/unit/test_migrations.py's and needs TEST_POSTGRES_URL): the
column and its nullability, that rows from before and rows the previous release writes stay valid and NULL, that a
set is stored and read back as a JSON list, that the downgrade drops exactly this column and keeps ``active_role``,
and that the model declares what the migration creates.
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

from transcribe_api.domain.models_dictation import AuditLog


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(_type, _compiler, **_kw):  # the unit suite has no Postgres
    return "JSON"


MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0030_audit_active_roles.py"
BEFORE = {"id", "event_type", "active_jurisdiction_id", "active_role"}


def _load():
    spec = importlib.util.spec_from_file_location("migration_0030", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    """A minimal audit_log as 0029 left it, with one row from before in it."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE audit_log (id CHAR(32) NOT NULL PRIMARY KEY, event_type VARCHAR,"
                " active_jurisdiction_id CHAR(32), active_role VARCHAR(32))"
            )
        )
        connection.execute(text("INSERT INTO audit_log VALUES ('a', 'transcript.view', 'j1', 'Judge')"))
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _columns(connection) -> dict:
    return {c["name"]: c for c in inspect(connection).get_columns("audit_log")}


def test_it_follows_0029():
    module = _load()
    assert (module.revision, module.down_revision) == ("0030", "0029")


def test_upgrade_adds_one_nullable_json_column(connection):
    _run(connection, "upgrade")

    columns = _columns(connection)
    assert set(columns) == BEFORE | {"active_roles"}
    assert columns["active_roles"]["nullable"] is True
    assert columns["active_roles"]["default"] is None
    assert isinstance(columns["active_roles"]["type"], JSON)  # JSONB is JSON on SQLite; JSONB itself on Postgres


def test_a_row_from_before_keeps_its_data_and_has_no_set(connection):
    _run(connection, "upgrade")

    row = connection.execute(
        text("SELECT event_type, active_jurisdiction_id, active_role, active_roles FROM audit_log")
    ).one()
    assert tuple(row) == ("transcript.view", "j1", "Judge", None)


def test_the_previous_release_can_still_insert_a_row(connection):
    _run(connection, "upgrade")

    connection.execute(text("INSERT INTO audit_log (id, event_type, active_role) VALUES ('b', 'x', 'Judge')"))

    assert connection.execute(text("SELECT active_roles FROM audit_log WHERE id = 'b'")).scalar_one() is None


def test_a_set_is_stored_and_read_back_as_a_json_list(connection):
    _run(connection, "upgrade")
    stored = ["Judge", "JurisdictionAdministrator"]

    connection.execute(text("UPDATE audit_log SET active_roles = :v WHERE id = 'a'"), {"v": json.dumps(stored)})

    raw = connection.execute(text("SELECT active_roles FROM audit_log WHERE id = 'a'")).scalar_one()
    assert json.loads(raw) == stored


def test_downgrade_removes_exactly_the_column_and_keeps_the_rows_and_the_role(connection):
    _run(connection, "upgrade")

    _run(connection, "downgrade")

    assert set(_columns(connection)) == BEFORE
    assert tuple(connection.execute(text("SELECT event_type, active_role FROM audit_log")).one()) == (
        "transcript.view",
        "Judge",
    )


def test_it_can_be_applied_again_after_a_downgrade(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    _run(connection, "upgrade")

    assert set(_columns(connection)) == BEFORE | {"active_roles"}


def test_the_model_declares_what_the_migration_creates(connection):
    _run(connection, "upgrade")
    migrated = _columns(connection)["active_roles"]

    declared = AuditLog.__table__.c.active_roles
    assert declared.nullable is migrated["nullable"] is True
    assert isinstance(declared.type, JSONB)
    assert declared.type.none_as_null is True  # SQL NULL, not a JSON null, as ``detail``
    assert not declared.foreign_keys
    assert not declared.index
    assert declared.server_default is None
    assert not [i for i in AuditLog.__table__.indexes if "active_roles" in {c.name for c in i.columns}]

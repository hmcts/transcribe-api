"""DIAAT-343: a deployment never overwrites wording edited in the live service.

The live wording is each jurisdiction's document_content row. Nothing that runs at
deployment may replace it: not get_document_content(), which only reads (a jurisdiction
without a row has none, and none is written), and not the migrations that run at startup,
of which 0021 only moves wording kept apart before content lists into lists, keeping every
word. The tests against a real database need TEST_POSTGRES_URL (a throwaway Postgres) and
are skipped without it.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from transcribe_api.documents import content_loader
from transcribe_api.runtime import migrations

needs_postgres = pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)"
)

IAC_ID = UUID("6a1c0f3e-3b7d-4c2a-9e51-1ac000000001")
EDITED_AT = "2026-03-04 05:06:07+00"

EDITED = {
    "lists": [
        {
            "id": "hearing-types",
            "name": "Hearing types",
            "parts": [{"id": "text", "name": "Hearing text", "tag": "HearingText", "kind": "long_text"}],
            "items": [
                {
                    "id": "cvp",
                    "title": "Video (CVP)",
                    "values": {"text": "Wording an admin changed in the live service"},
                    "retired": False,
                }
            ],
        }
    ]
}


# Without a database ---------------------------------------------------------------------


class _Result:
    def __init__(self, value):
        self.value = value

    def first(self):
        return self.value


class _FakeSession:
    """A document_content table of at most one row, which records every write."""

    def __init__(self, row, writes: list[str]):
        self.row = row
        self.writes = writes
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def exec(self, statement):
        # get_document_content selects updated_at first, then the whole row.
        self.reads += 1
        if self.row is not None and self.reads == 1:
            return _Result(self.row.updated_at)
        return _Result(self.row)

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def execute(self, statement):
        self.writes.append("execute")

    def commit(self):
        self.writes.append("commit")

    def rollback(self):
        self.writes.append("rollback")


@pytest.fixture(autouse=True)
def _fresh_cache():
    content_loader._cache.clear()
    yield
    content_loader._cache.clear()


def _table(monkeypatch, row, writes):
    monkeypatch.setattr("sqlmodel.Session", lambda engine: _FakeSession(row, writes))
    monkeypatch.setattr("transcribe_api.runtime.db_connection.get_engine", lambda: object())


def test_an_existing_row_is_returned_and_never_written(monkeypatch):
    from datetime import UTC, datetime

    from transcribe_api.domain.models_dictation import DocumentContent

    writes: list[str] = []
    row = DocumentContent(id=1, jurisdiction_id=IAC_ID, content=EDITED, updated_at=datetime(2026, 3, 4, tzinfo=UTC))
    _table(monkeypatch, row, writes)

    assert content_loader.get_document_content(IAC_ID) == EDITED
    assert content_loader.get_document_content(IAC_ID) == EDITED  # from the cache
    assert writes == []


def test_a_jurisdiction_without_a_row_has_no_wording_and_none_is_written(monkeypatch):
    writes: list[str] = []
    _table(monkeypatch, None, writes)

    assert content_loader.get_document_content(IAC_ID) == {}
    assert writes == []


# With a real database -------------------------------------------------------------------


def _reset_database(engine) -> None:
    from sqlalchemy import text

    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))


def _insert_edited_row(engine, content: dict, *, with_jurisdiction: bool = True) -> None:
    from sqlalchemy import text

    # Without a jurisdiction: a row as written before migration 0006 gave rows one.
    sql = (
        "INSERT INTO document_content (id, content, updated_at, jurisdiction_id) VALUES (1, CAST(:c AS jsonb), :t, :j)"
        if with_jurisdiction
        else "INSERT INTO document_content (id, content, updated_at) VALUES (1, CAST(:c AS jsonb), :t)"
    )
    with engine.begin() as connection:
        connection.execute(text(sql), {"c": json.dumps(content), "t": EDITED_AT, "j": str(IAC_ID)})


def _stored_rows(engine) -> list[tuple]:
    from sqlalchemy import text

    with engine.connect() as connection:
        rows = connection.execute(text("SELECT id, content, updated_at FROM document_content ORDER BY id")).all()
    return [tuple(r) for r in rows]


@pytest.fixture
def engine(monkeypatch):
    from sqlalchemy import create_engine

    engine = create_engine(os.environ["TEST_POSTGRES_URL"])
    _reset_database(engine)
    monkeypatch.setattr("transcribe_api.runtime.db_connection.get_engine", lambda: engine)
    yield engine
    engine.dispose()


@needs_postgres
def test_get_document_content_keeps_an_edited_row(engine):
    migrations.run_migrations(engine)
    _insert_edited_row(engine, EDITED)
    before = _stored_rows(engine)

    assert content_loader.get_document_content(IAC_ID) == EDITED
    assert _stored_rows(engine) == before
    assert len(before) == 1


@needs_postgres
def test_get_document_content_writes_nothing_when_there_is_no_row(engine):
    migrations.run_migrations(engine)

    assert content_loader.get_document_content(IAC_ID) == {}
    assert _stored_rows(engine) == []


@needs_postgres
def test_migrations_keep_an_edited_row(engine):
    """Lists written before this release's migrations survive the upgrade, and a second."""
    migrations.run_migrations(engine)
    _insert_edited_row(engine, EDITED)
    before = _stored_rows(engine)

    migrations.run_migrations(engine)
    assert _stored_rows(engine) == before


@needs_postgres
def test_migrations_move_wording_kept_apart_into_lists_keeping_every_word(engine):
    """A row written under 0001, with the IAC's wording kept apart as releases before content
    lists kept it, comes out of the upgrade as lists holding the same words."""
    from alembic import command

    with engine.begin() as connection:
        config = migrations.alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "0001")
    kept_apart = {
        "hearing_types": [
            {"id": "cvp", "title": "Video", "hearing_title": "H", "hearing_description": "By **video**."}
        ],
        "legal_frameworks": [
            {"id": "b", "title": "Second", "rank": 2, "content": "Two.", "issues": ["Issue 2"]},
            {"id": "a", "title": "First", "rank": 1, "content": "One.", "issues": []},
        ],
        "anonymity": {"statuses": [{"id": "none", "title": "None", "content": "[DELETE]", "header": ""}]},
    }
    _insert_edited_row(engine, kept_apart, with_jurisdiction=False)

    migrations.run_migrations(engine)
    [(row_id, content, updated_at)] = _stored_rows(engine)
    assert row_id == 1
    assert updated_at.isoformat().startswith("2026-03-04T05:06:07")
    assert set(content) == {"lists"}
    lists = {lst["id"]: lst for lst in content["lists"]}
    # The IAC used the decision template: all three, its legal frameworks in rank order.
    assert [i["id"] for i in lists["legal_frameworks"]["items"]] == ["a", "b"]
    assert lists["legal_frameworks"]["items"][1]["values"] == {"content": "Two.", "issues": ["Issue 2"]}
    assert lists["hearing_types"]["items"][0]["values"]["hearing_description"] == "By **video**."
    assert lists["anonymity"]["items"][0]["values"]["content"] == "[DELETE]"

    migrations.run_migrations(engine)
    assert _stored_rows(engine) == [(row_id, content, updated_at)]


@needs_postgres
def test_0021_waits_for_a_wording_change_under_way_and_keeps_it(engine):
    """During a rolling deployment, a pod of the previous release may be changing the wording
    as 0021 runs: 0021 waits for it, then moves what it saved, not what was there before."""
    import threading

    from sqlalchemy import text

    from alembic import command

    def upgrade(revision: str) -> None:
        with engine.begin() as connection:
            config = migrations.alembic_config()
            config.attributes["connection"] = connection
            command.upgrade(config, revision)

    upgrade("0020")
    framework = {"id": "a", "title": "First", "rank": 1, "content": "One.", "issues": []}
    _insert_edited_row(engine, {"legal_frameworks": [framework]})

    errors: list[BaseException] = []

    def migrate() -> None:
        try:
            upgrade("0021")
        except BaseException as exc:  # reported below
            errors.append(exc)

    with engine.connect() as pod:
        change = pod.begin()  # the previous release's wording change: the row locked FOR UPDATE
        pod.execute(text("SELECT content FROM document_content WHERE id = 1 FOR UPDATE"))
        migration = threading.Thread(target=migrate)
        migration.start()
        migration.join(timeout=2)
        assert migration.is_alive()  # waiting for the change
        added = {"id": "c", "title": "Added meanwhile", "rank": 2, "content": "Three.", "issues": []}
        pod.execute(
            text("UPDATE document_content SET content = CAST(:c AS jsonb) WHERE id = 1"),
            {"c": json.dumps({"legal_frameworks": [framework, added]})},
        )
        change.commit()
    migration.join(timeout=30)

    assert errors == []
    [(_, content, _)] = _stored_rows(engine)
    [frameworks] = [lst for lst in content["lists"] if lst["id"] == "legal_frameworks"]
    assert [item["id"] for item in frameworks["items"]] == ["a", "c"]


@needs_postgres
def test_0021_downgrade_puts_back_the_setting_a_save_dropped(engine):
    """After the upgrade a settings save drops the retired template setting; the downgrade
    puts it back (JSONB), so the previous release reads the hearing types again."""
    from sqlalchemy import text

    from alembic import command

    def migrate(revision: str, *, down: bool = False) -> None:
        with engine.begin() as connection:
            config = migrations.alembic_config()
            config.attributes["connection"] = connection
            (command.downgrade if down else command.upgrade)(config, revision)

    migrate("0020")
    hearing = {"id": "cvp", "title": "Video", "hearing_title": "H", "hearing_description": "By video."}
    _insert_edited_row(engine, {"hearing_types": [hearing], "legal_frameworks": []})
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE jurisdiction SET settings = settings || '{\"template\": \"iac_decision\"}' WHERE id = :id"),
            {"id": str(IAC_ID)},
        )
    migrate("0021")
    with engine.begin() as connection:  # a settings save under this release
        connection.execute(
            text(
                "UPDATE jurisdiction SET settings = (settings - 'template')"
                " || '{\"wording\": {\"help.subtitle\": \"Saved meanwhile\"}}' WHERE id = :id"
            ),
            {"id": str(IAC_ID)},
        )

    migrate("0020", down=True)
    with engine.connect() as connection:
        settings = connection.execute(
            text("SELECT settings FROM jurisdiction WHERE id = :id"), {"id": str(IAC_ID)}
        ).scalar_one()
    assert settings["template"] == "iac_decision"
    assert settings["wording"] == {"help.subtitle": "Saved meanwhile"}  # the save's change kept
    [(_, content, _)] = _stored_rows(engine)
    assert content["hearing_types"][0]["hearing_description"] == "By video."


@needs_postgres
def test_wording_an_old_pod_saves_after_0021_is_read_and_kept(engine):
    """During a rolling deployment, after 0021 has run, a pod of the previous release adds a
    legal framework the old way. This release reads it as part of the list, and its next
    save writes the lists alone, the framework included."""
    from sqlalchemy import text
    from sqlmodel import Session

    migrations.run_migrations(engine)
    lists = {"lists": [{"id": "legal_frameworks", "name": "Legal frameworks", "parts": [], "items": []}]}
    _insert_edited_row(engine, lists)
    old_pod = {**lists, "legal_frameworks": [{"id": "article8", "title": "Article 8 ECHR", "content": "Family life."}]}
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE document_content SET content = CAST(:c AS jsonb), updated_at = now() WHERE id = 1"),
            {"c": json.dumps(old_pod)},
        )

    read = content_loader.get_document_content(IAC_ID)
    assert [item["id"] for item in read["lists"][0]["items"]] == ["article8"]
    assert "legal_frameworks" not in read

    with Session(engine) as session:  # a change under this release
        content = content_loader.document_content_in(session, IAC_ID, lock="update")
        content_loader.save_document_content_in(session, IAC_ID, content)
    [(_, stored, _)] = _stored_rows(engine)
    assert set(stored) == {"lists"}
    assert [item["id"] for item in stored["lists"][0]["items"]] == ["article8"]


@needs_postgres
def test_startup_keeps_an_edited_row(engine, monkeypatch):
    """The real startup path: migrate, check the settings, serve a request that reads the content."""
    migrations.run_migrations(engine)
    _insert_edited_row(engine, EDITED)
    before = _stored_rows(engine)
    monkeypatch.setenv("RUN_MIGRATIONS", "true")
    from transcribe_api.api.app import create_app

    with TestClient(create_app()):
        assert content_loader.get_document_content(IAC_ID) == EDITED

    assert _stored_rows(engine) == before

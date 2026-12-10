"""DIAAT-342 on a real PostgreSQL (TEST_POSTGRES_URL, a throwaway one): migration 0006
keeps the IAC's row as it was, id 1 stays the IAC's, and the first-read seed and the first
saves of a new jurisdiction are race-safe.

Skipped without TEST_POSTGRES_URL: run it (see tests/unit/test_migrations.py) before
changing 0006.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from alembic import command
from transcribe_api.documents import content_loader
from transcribe_api.runtime import migrations

IAC_ID = UUID("6a1c0f3e-3b7d-4c2a-9e51-1ac000000001")

needs_postgres = pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)"
)
pytestmark = needs_postgres


@pytest.fixture
def pg(fresh_postgres, monkeypatch):
    """A freshly migrated database, which the content loader and saver use."""
    from transcribe_api.runtime import db_connection

    monkeypatch.setattr(db_connection, "get_engine", lambda: fresh_postgres)
    content_loader.clear_cache()
    yield fresh_postgres
    content_loader.clear_cache()


def _add_jurisdiction(engine, code: str, **columns) -> UUID:
    jurisdiction_id = uuid4()
    names = "".join(f", {name}" for name in columns)
    values = "".join(f", :{name}" for name in columns)
    with engine.begin() as connection:
        connection.execute(
            text(
                f"INSERT INTO jurisdiction (id, code, name, enabled, settings, created_datetime, updated_datetime{names})"
                f" VALUES (:id, :code, :code, true, '{{}}', now(), now(){values})"
            ),
            {"id": jurisdiction_id, "code": code, **columns},
        )
    return jurisdiction_id


def _rows(engine) -> list[tuple]:
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT id, jurisdiction_id, content::text FROM document_content ORDER BY id")
        ).all()


# ---------------------------------------------------------------------------
# Id 1 is the IAC's
# ---------------------------------------------------------------------------


def test_a_fresh_database_numbers_other_jurisdictions_from_2_whichever_is_saved_first(pg):
    et, sscs = _add_jurisdiction(pg, "ET"), _add_jurisdiction(pg, "SSCS")
    # Other jurisdictions save before the IAC's row exists (nobody has read it yet).
    content_loader.save_document_content(et, {"hearing_types": [], "legal_frameworks": [], "anonymity": {}})
    content_loader.save_document_content(sscs, {"hearing_types": [], "legal_frameworks": [], "anonymity": {}})
    # Then the IAC's is seeded by the first read, with id 1.
    content_loader.get_document_content(IAC_ID)

    rows = _rows(pg)
    assert [(r[0], r[1]) for r in rows] == [(1, IAC_ID), (2, et), (3, sscs)]
    bundled = json.loads(
        (content_loader.CONTENT_FILE).read_text(encoding="utf-8")
    )
    assert json.loads(rows[0][2]) == bundled  # seeded from the bundled file


def test_the_database_refuses_id_1_for_any_jurisdiction_but_the_iac(pg):
    et = _add_jurisdiction(pg, "ET")
    with pytest.raises(IntegrityError, match="ck_document_content_id_1_is_iac"), pg.begin() as connection:
        connection.execute(
            text("INSERT INTO document_content (id, jurisdiction_id, content, updated_at) VALUES (1, :j, '{}', now())"),
            {"j": et},
        )


def test_the_database_keeps_one_row_per_jurisdiction_and_none_without_one(pg):
    et = _add_jurisdiction(pg, "ET")
    insert = text("INSERT INTO document_content (jurisdiction_id, content, updated_at) VALUES (:j, '{}', now())")
    with pg.begin() as connection:
        connection.execute(insert, {"j": et})
    with pytest.raises(IntegrityError), pg.begin() as connection:
        connection.execute(insert, {"j": et})
    with pytest.raises(IntegrityError), pg.begin() as connection:  # no such jurisdiction
        connection.execute(insert, {"j": uuid4()})
    with pytest.raises(IntegrityError), pg.begin() as connection:  # no jurisdiction named: the IAC, id generated
        connection.execute(text("INSERT INTO document_content (content, updated_at) VALUES ('{}', now())"))
        connection.execute(text("INSERT INTO document_content (content, updated_at) VALUES ('{}', now())"))


def test_a_pod_of_the_previous_release_seeding_id_1_without_a_jurisdiction_is_the_iacs(pg):
    """During a rollout: the old code inserts (id=1, content, updated_at) only."""
    with pg.begin() as connection:
        connection.execute(text("INSERT INTO document_content (id, content, updated_at) VALUES (1, '{}', now())"))
    assert [(r[0], r[1]) for r in _rows(pg)] == [(1, IAC_ID)]


# ---------------------------------------------------------------------------
# Races
# ---------------------------------------------------------------------------


def _in_threads(count: int, target) -> list[BaseException]:
    barrier = threading.Barrier(count)
    errors: list[BaseException] = []

    def run(n: int) -> None:
        try:
            barrier.wait()
            target(n)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def test_instances_reading_the_iacs_wording_for_the_first_time_seed_it_once(pg, caplog):
    """The first request after a deployment, on every pod at once: one row, the same
    content for all, and no failed insert (ON CONFLICT DO NOTHING, not an error caught)."""
    results: list[dict] = []
    caplog.set_level(logging.WARNING, logger=content_loader.logger.name)
    for _round in range(5):
        with pg.begin() as connection:
            connection.execute(text("DELETE FROM document_content"))
        content_loader.clear_cache()
        results.clear()
        errors = _in_threads(8, lambda _n: results.append(content_loader.get_document_content(IAC_ID)))
        assert errors == []
        assert len(results) == 8
        assert all(r == results[0] for r in results)
        assert [(r[0], r[1]) for r in _rows(pg)] == [(1, IAC_ID)]
    assert "Failed to seed" not in caplog.text


def test_first_saves_of_a_new_jurisdiction_at_once_make_one_row(pg):
    et = _add_jurisdiction(pg, "ET")
    contents = [{"hearing_types": [], "legal_frameworks": [{"id": f"f{n}"}], "anonymity": {}} for n in range(8)]
    errors = _in_threads(8, lambda n: content_loader.save_document_content(et, contents[n]))
    assert errors == []
    rows = _rows(pg)
    assert len(rows) == 1 and rows[0][0] >= 2 and rows[0][1] == et
    assert json.loads(rows[0][2]) in contents  # one save's, whole
    assert content_loader.get_document_content(et) in contents


def test_saves_of_two_jurisdictions_at_once_do_not_touch_each_other(pg):
    et, sscs = _add_jurisdiction(pg, "ET"), _add_jurisdiction(pg, "SSCS")
    errors = _in_threads(
        8,
        lambda n: content_loader.save_document_content(
            [et, sscs][n % 2], {"hearing_types": [], "legal_frameworks": [{"id": ["et", "sscs"][n % 2]}], "anonymity": {}}
        ),
    )
    assert errors == []
    content_loader.clear_cache()
    assert content_loader.get_document_content(et)["legal_frameworks"] == [{"id": "et"}]
    assert content_loader.get_document_content(sscs)["legal_frameworks"] == [{"id": "sscs"}]


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------

EDITED = {
    "hearing_types": [{"id": "face_to_face", "title": "Face to face — édité", "hearing_title": "H", "hearing_description": "D"}],
    "legal_frameworks": [{"id": "own", "title": "Own", "rank": 1, "content": "c \"quoted\" \\ ünï", "issues": ["i"]}],
    "anonymity": {"statuses": []},
}


def _migrate(engine, revision: str, *, down: bool = False) -> None:
    with engine.begin() as connection:
        config = migrations.alembic_config()
        config.attributes["connection"] = connection
        (command.downgrade if down else command.upgrade)(config, revision)


def _version(engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def test_0006_keeps_the_iacs_row_unchanged_and_reverses():
    """An existing, edited IAC row survives upgrade and downgrade value for value: its id,
    content and updated_at (to the microsecond), which every instance's cache is keyed on."""
    engine = create_engine(os.environ["TEST_POSTGRES_URL"])
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
        _migrate(engine, "0005")
        assert _version(engine) == "0005"
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO document_content (id, content, updated_at)"
                    " VALUES (1, CAST(:content AS jsonb), '2026-03-04 05:06:07.123456+00')"
                ),
                {"content": json.dumps(EDITED)},
            )
        snapshot = "SELECT id, content::text, updated_at::text FROM document_content ORDER BY id"
        with engine.connect() as connection:
            before = connection.execute(text(snapshot)).all()
        assert len(before) == 1

        _migrate(engine, "0006")
        assert _version(engine) == "0006"  # it ran
        with engine.connect() as connection:
            assert connection.execute(text(snapshot)).all() == before
            assert connection.execute(text("SELECT jurisdiction_id FROM document_content")).scalar_one() == IAC_ID

        # The application reads it as it is: no re-seed, no change.
        from transcribe_api.runtime import db_connection

        original = db_connection.get_engine
        db_connection.get_engine = lambda: engine
        try:
            content_loader.clear_cache()
            assert content_loader.get_document_content(IAC_ID) == EDITED
        finally:
            db_connection.get_engine = original
            content_loader.clear_cache()
        with engine.connect() as connection:
            assert connection.execute(text(snapshot)).all() == before

        # Another jurisdiction's row goes with a downgrade; the IAC's is as it was.
        with engine.begin() as connection:
            et = _add_jurisdiction(engine, "ET", auto_enrol=False)  # required until 0011 drops it
            connection.execute(
                text("INSERT INTO document_content (jurisdiction_id, content, updated_at) VALUES (:j, '{}', now())"),
                {"j": et},
            )
        _migrate(engine, "0005", down=True)
        assert _version(engine) == "0005"
        with engine.connect() as connection:
            assert connection.execute(text(snapshot)).all() == before
            columns = connection.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name = 'document_content'")
            ).scalars().all()
        assert sorted(columns) == ["content", "id", "updated_at"]

        # And it can be upgraded again.
        _migrate(engine, "head")
        with engine.connect() as connection:
            assert connection.execute(text(snapshot)).all() == before
    finally:
        engine.dispose()


def test_0006_on_a_database_without_the_row_creates_none_and_reserves_id_1():
    engine = create_engine(os.environ["TEST_POSTGRES_URL"])
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
        _migrate(engine, "0005")
        _migrate(engine, "head")
        assert _rows(engine) == []  # the first read seeds it, as before
        et = _add_jurisdiction(engine, "ET")
        with engine.begin() as connection:
            new_id = connection.execute(
                text("INSERT INTO document_content (jurisdiction_id, content, updated_at) VALUES (:j, '{}', now()) RETURNING id"),
                {"j": et},
            ).scalar_one()
        assert new_id == 2
    finally:
        engine.dispose()


def test_0006_after_rows_were_inserted_with_ids_keeps_numbering_from_2():
    """A sequence already past 1 (the old code never used it) is put back to 2."""
    engine = create_engine(os.environ["TEST_POSTGRES_URL"])
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
        _migrate(engine, "0005")
        with engine.begin() as connection:
            for _ in range(3):  # nextval used, rows deleted
                connection.execute(text("SELECT nextval('document_content_id_seq')"))
        _migrate(engine, "head")
        et = _add_jurisdiction(engine, "ET")
        with engine.begin() as connection:
            new_id = connection.execute(
                text("INSERT INTO document_content (jurisdiction_id, content, updated_at) VALUES (:j, '{}', now()) RETURNING id"),
                {"j": et},
            ).scalar_one()
        assert new_id == 2
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Template saves and list changes take turns
# ---------------------------------------------------------------------------


def test_changes_to_a_jurisdictions_wording_take_turns_with_what_reads_its_lists(pg):
    """A change locks the wording alone, from its checks to its write; template saves and
    judges' drafts share it. Each in one transaction: nothing waits holding a second
    connection."""
    from sqlalchemy.exc import OperationalError
    from sqlmodel import Session

    et, sscs = _add_jurisdiction(pg, "ET"), _add_jurisdiction(pg, "SSCS")
    content_loader.save_document_content(et, {"hearing_types": [], "legal_frameworks": [], "anonymity": {}})
    content_loader.save_document_content(sscs, {"hearing_types": [], "legal_frameworks": [], "anonymity": {}})

    def blocked(jurisdiction_id: UUID, take) -> bool:
        """Whether ``take`` would have to wait now."""
        with Session(pg) as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            try:
                take(session, jurisdiction_id)
            except OperationalError:
                return True
            return False

    def change(session, jurisdiction_id):
        content_loader.document_content_in(session, jurisdiction_id, lock="update")

    def template_save(session, jurisdiction_id):
        content_loader.document_content_in(session, jurisdiction_id, lock="share")

    draft = content_loader.share_document_content

    with Session(pg) as session:
        wording = content_loader.document_content_in(session, et, lock="update")
        assert wording["hearing_types"] == []
        assert blocked(et, change)
        assert blocked(et, template_save)
        assert blocked(et, draft)
        assert not blocked(sscs, change)  # another jurisdiction's
        wording["hearing_types"] = [{"id": "cvp", "title": "Video"}]
        content_loader.save_document_content_in(session, et, wording)  # commits: the lock ends
        assert not blocked(et, change)
    with Session(pg) as saving, Session(pg) as drafting:
        template_save(saving, et)
        draft(drafting, et)  # shares it with the template save
        assert blocked(et, change)
        saving.commit()
        drafting.commit()
    assert not blocked(et, change)
    assert content_loader.get_document_content(et)["hearing_types"] == [{"id": "cvp", "title": "Video"}]


def test_wording_never_saved_is_locked_all_the_same(pg):
    """Without a row there would be nothing to lock, though the IAC has its bundled
    wording: whoever locks it first adds the row, and the others wait for them."""
    from sqlalchemy.exc import OperationalError
    from sqlmodel import Session

    _add_jurisdiction(pg, "ET")

    def waits(take) -> bool:
        with Session(pg) as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            try:
                take(session)
            except OperationalError:
                return True
            return False

    def change(session):
        content_loader.document_content_in(session, IAC_ID, lock="update")

    def draft(session):
        content_loader.share_document_content(session, IAC_ID)

    assert _rows(pg) == []
    with Session(pg) as drafting:
        draft(drafting)  # adds the row, not yet committed
        assert waits(change)
        drafting.commit()
    assert [r[1] for r in _rows(pg)] == [IAC_ID]
    assert not waits(change)


def test_a_settings_change_lets_rows_pointing_at_the_jurisdiction_be_added_meanwhile(pg):
    """A settings change locks the jurisdiction, then waits for the legal wording's lock;
    an upload or a draft holds that lock while adding a row pointing at the jurisdiction.
    Were the jurisdiction locked against that row's key check, each would wait for the
    other (a deadlock): it is locked only against other changes to it."""
    from sqlalchemy.exc import OperationalError
    from sqlmodel import Session

    from transcribe_api import jurisdictions_admin

    et = _add_jurisdiction(pg, "ET")
    with Session(pg) as settings_change:
        jurisdictions_admin._jurisdiction(settings_change, "ET", lock=True)
        with Session(pg) as draft:
            draft.execute(text("SET LOCAL lock_timeout = '100ms'"))
            content_loader.share_document_content(draft, et)  # adds ET's row, pointing at it
            draft.commit()
        with Session(pg) as other_change, pytest.raises(OperationalError):
            other_change.execute(text("SET LOCAL lock_timeout = '100ms'"))
            jurisdictions_admin._jurisdiction(other_change, "ET", lock=True)
    assert [r[1] for r in _rows(pg)] == [et]


def test_a_change_to_wording_never_saved_adds_its_row_to_lock(pg):
    from sqlmodel import Session

    et = _add_jurisdiction(pg, "ET")
    with Session(pg) as session:
        wording = content_loader.document_content_in(session, et, lock="update")
        wording["legal_frameworks"] = [{"id": "own", "title": "Own", "rank": 1, "content": "c"}]
        content_loader.save_document_content_in(session, et, wording)
    assert [f["id"] for f in content_loader.get_document_content(et)["legal_frameworks"]] == ["own"]

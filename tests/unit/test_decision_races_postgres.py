"""DIAAT-538 on a real PostgreSQL (TEST_POSTGRES_URL, a throwaway database; skipped without one): what SQLite cannot show.

SQLite leaves ``FOR UPDATE`` out, so the lock order of the decision writes is only read there (``test_decision_store``),
and the races are only simulated (``test_decision_versions``). Here two requests really run at once, each on its own
connection, through the real application: a Details save racing a "Create version" (the first one too) and a restore, a
first edit racing a first "Create version", and deleting the hearing racing a decision save. Every pair finishes (no
deadlock, no error: each request answers, or is refused with a 409 or a 404), and the Details save is never lost.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from tests.unit import test_decision_store as store
from tests.unit.test_decision_store import OCTET, dictated_tag, make_hearing, put
from tests.unit.test_jurisdiction_templates_api import VALUES
from transcribe_api.domain import hearings
from transcribe_api.domain.models_recording import Hearing, HearingDecision, HearingDecisionVersion, HearingWorkspace

pytestmark = [
    pytest.mark.real_jurisdictions,
    pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)"),
]

# The fixtures of the store's tests, shared by name.
_fresh_layout_cache = store._fresh_layout_cache
stored_decisions_on = store.stored_decisions_on
judge = store.judge
template = store.template
admin_app = store.admin_app
as_admin = store.as_admin
as_et_judge = store.as_et_judge
et = store.et
judge_app = store.judge_app
stored = store.stored

ROUNDS = 5
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "30s"


@pytest.fixture
def jurisdiction_db(fresh_postgres, monkeypatch):
    """The conftest's ``jurisdiction_db``, on the throwaway Postgres (migrated to head) instead of SQLite."""
    from transcribe_api.documents import content_loader
    from transcribe_api.domain import audit, interface_dictation, jurisdictions
    from transcribe_api.domain.auth import dependencies_dictation
    from transcribe_api.runtime import db_connection

    engine = fresh_postgres

    @event.listens_for(engine, "connect")
    def bounded(connection, _record):
        # A request left waiting on a lock (a deadlock PostgreSQL did not see, say) fails within seconds, so the threads
        # of ``at_once`` always end and a test reports the error instead of hanging.
        with connection.cursor() as cursor:
            cursor.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'; SET statement_timeout = '{STATEMENT_TIMEOUT}'")
        # Committed: a setting made in a transaction is undone by its rollback, and a session that only read rolls back
        # before the pool hands the connection on.
        connection.commit()

    engine.dispose()  # every connection from here on is opened with them
    monkeypatch.setattr(jurisdictions, "get_engine", lambda: engine)
    monkeypatch.setattr(db_connection, "get_engine", lambda: engine)
    monkeypatch.setattr(interface_dictation, "engine", engine)
    monkeypatch.setattr(dependencies_dictation, "get_engine", lambda: engine)
    monkeypatch.setattr(audit, "get_engine", lambda: engine)
    content_loader.clear_cache()
    jurisdictions._jurisdiction_ids.clear()
    jurisdictions._jurisdiction_codes.clear()
    yield engine
    event.remove(engine, "connect", bounded)
    content_loader.clear_cache()
    jurisdictions._jurisdiction_ids.clear()
    jurisdictions._jurisdiction_codes.clear()


def at_once(*calls: Callable[[], Any]) -> list[Any]:
    """Run the calls together, each on its own thread (and so its own connection), released at the same moment. An
    error in any (a deadlock is one) is raised here. A call blocked on a lock ends with the connections' lock and
    statement timeouts (``jurisdiction_db``), well before the wait here, so the pool always shuts down."""
    barrier = threading.Barrier(len(calls))

    def run(call: Callable[[], Any]) -> Any:
        barrier.wait(timeout=10)
        return call()

    with ThreadPoolExecutor(len(calls)) as pool:
        futures = [pool.submit(run, call) for call in calls]
        return [future.result(timeout=60) for future in futures]


def details_save(engine, hearing_id: UUID, template: dict, party1: str) -> hearings.WorkspaceSaved:
    """A Details save, as ``PUT /hearing-records/{h}/workspace`` makes it (last write wins), on its own connection."""
    owner = store.judge_user(engine)
    tag = dictated_tag(template)
    transcript = {f"box:{tag}": [{"speaker": "Judge", "text": store.SAID, "timestamp": "10:01:02"}]}
    form_data = {"template": {"id": template["id"], "values": {**VALUES, "Party1": party1}}, "notes": store.NOTES}
    with Session(engine) as session:
        hearing = session.get(Hearing, hearing_id)
        assert hearing is not None
        return hearings.save_workspace(
            session, hearings._record(hearing), owner.id, hearing.jurisdiction_id, transcript, form_data
        )


def party1(engine, hearing_id: UUID) -> str:
    with Session(engine) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        assert workspace is not None
        return workspace.form_data["template"]["values"]["Party1"]


def token(client, hearing_id: UUID) -> int:
    return store.get(client, hearing_id).json()["version"]


def create(client, hearing_id: UUID):
    return client.post(f"/api/decisions/{hearing_id}/versions")


def edit(client, hearing_id: UUID, tag: str, words: str, version: int | None):
    body = json.dumps({"paragraphs": [words], "version": version})
    return client.put(f"/api/decisions/{hearing_id}/blocks/{tag}", content=body, headers=OCTET)


def restore(client, hearing_id: UUID, number: int, version: int):
    return client.post(
        f"/api/decisions/{hearing_id}/versions/{number}/restore",
        content=json.dumps({"version": version}),
        headers=OCTET,
    )


def test_details_saves_racing_create_version_all_finish_and_each_is_kept(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert put(judge, hearing_id).status_code == 201
    tag = dictated_tag(template)
    for n in range(ROUNDS):
        assert edit(judge, hearing_id, tag, f"Edit {n}.", token(judge, hearing_id)).status_code == 200

        saved, made = at_once(
            lambda n=n: details_save(jurisdiction_db, hearing_id, template, f"Party {n}"),
            lambda: create(judge, hearing_id),
        )

        assert saved.status == "saved"
        assert made.status_code in (200, 409), made.text
        assert party1(jurisdiction_db, hearing_id) == f"Party {n}"  # the Details save is never lost
    # Kept again now, the newest version holds the last Details save.
    assert create(judge, hearing_id).status_code == 200
    with Session(jurisdiction_db) as session:
        newest = session.exec(select(HearingDecisionVersion).order_by(HearingDecisionVersion.number.desc())).first()
        assert newest is not None and newest.snapshot["answers"]["Party1"] == f"Party {ROUNDS - 1}"


def test_details_saves_racing_a_restore_all_finish_in_one_order_or_the_other(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert put(judge, hearing_id).status_code == 201
    original = VALUES["Party1"]
    for n in range(ROUNDS):
        details_save(
            jurisdiction_db, hearing_id, template, f"Before {n}"
        )  # version 1 differs from it: a restore writes
        held = token(judge, hearing_id)

        saved, restored = at_once(
            lambda n=n: details_save(jurisdiction_db, hearing_id, template, f"Party {n}"),
            lambda held=held: restore(judge, hearing_id, 1, held),
        )

        assert saved.status == "saved"
        assert restored.status_code in (200, 409), restored.text
        # One after the other, whichever went first: the restore's answer, or the Details save on top of it.
        assert party1(jurisdiction_db, hearing_id) in (original, f"Party {n}")


def test_a_first_details_save_racing_a_first_create_version_all_finish(judge, template, jurisdiction_db, et):
    for n in range(ROUNDS):
        hearing_id = make_hearing(jurisdiction_db, et, template, workspace=False)

        saved, made = at_once(
            lambda hearing_id=hearing_id, n=n: details_save(jurisdiction_db, hearing_id, template, f"Party {n}"),
            lambda hearing_id=hearing_id: create(judge, hearing_id),
        )

        assert saved.status == "saved" and saved.created
        assert made.status_code in (200, 409), made.text
        assert party1(jurisdiction_db, hearing_id) == f"Party {n}"
        if made.status_code == 200:
            # Version 1 was kept before the Details save (no answers) or after it (its answers): never a mix.
            with Session(jurisdiction_db) as session:
                first = session.exec(
                    select(HearingDecisionVersion)
                    .join(HearingDecision, HearingDecision.id == HearingDecisionVersion.decision_id)
                    .where(HearingDecision.hearing_id == hearing_id, HearingDecisionVersion.number == 1)
                ).one()
                assert (first.snapshot.get("answers") or {}).get("Party1") in (None, "", f"Party {n}")


def test_a_first_edit_racing_a_first_create_version_both_finish(judge, template, jurisdiction_db, et):
    tag = dictated_tag(template)
    for n in range(ROUNDS):
        hearing_id = make_hearing(jurisdiction_db, et, template)

        edited, made = at_once(
            lambda hearing_id=hearing_id, n=n: edit(judge, hearing_id, tag, f"Mine {n}.", None),
            lambda hearing_id=hearing_id: create(judge, hearing_id),
        )

        assert edited.status_code in (200, 409), edited.text
        assert made.status_code in (200, 409), made.text
        with Session(jurisdiction_db) as session:
            assert len(session.exec(select(HearingDecision).where(HearingDecision.hearing_id == hearing_id)).all()) == 1


def test_deleting_the_hearing_racing_a_decision_save_both_finish(judge, template, jurisdiction_db, et):
    tag = dictated_tag(template)
    for n in range(ROUNDS):
        hearing_id = make_hearing(jurisdiction_db, et, template)
        assert put(judge, hearing_id).status_code == 201
        held = token(judge, hearing_id)

        def delete(hearing_id=hearing_id):
            with Session(jurisdiction_db) as session:
                return hearings.delete_hearing_records(session, hearing_id)

        deleted, edited = at_once(
            delete, lambda hearing_id=hearing_id, held=held: edit(judge, hearing_id, tag, "x", held)
        )

        assert deleted is not None
        assert edited.status_code in (200, 404, 409), edited.text
        with Session(jurisdiction_db) as session:
            assert session.get(Hearing, hearing_id) is None
            assert session.exec(select(HearingDecision).where(HearingDecision.hearing_id == hearing_id)).first() is None


def test_the_race_connections_give_up_on_a_lock_within_seconds(jurisdiction_db):
    """Copilot review: so a blocked request ends and ``at_once`` never waits for ever on its threads, on every connection
    the pool hands out, a reused one too (the settings are committed, so a rollback does not undo them)."""
    from sqlalchemy import text

    def settings() -> tuple[str, str]:
        with jurisdiction_db.connect() as connection:
            found = (
                connection.execute(text("SHOW lock_timeout")).scalar(),
                connection.execute(text("SHOW statement_timeout")).scalar(),
            )
            connection.rollback()  # as a session that only read leaves it
            return found

    assert settings() == (LOCK_TIMEOUT, STATEMENT_TIMEOUT)
    # The connection back from the pool, after that rollback (and a session's): the settings are still there.
    with Session(jurisdiction_db) as session:
        session.exec(select(Hearing)).all()
        session.rollback()
    assert settings() == (LOCK_TIMEOUT, STATEMENT_TIMEOUT)

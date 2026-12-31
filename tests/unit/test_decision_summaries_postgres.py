"""DIAAT-542 on a real PostgreSQL (TEST_POSTGRES_URL, a throwaway database; skipped without one).

What SQLite cannot show: the hearing list's ``decision_summaries`` reads a ``ready`` as ``draft`` once the workspace was
saved after it (by revision, or by time for a mark from before 0036), and says whether a version was issued (also after a reopen), in the one query it always was: an outer
join on the workspace and a correlated ``EXISTS`` on the locked versions.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlmodel import Session

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from transcribe_api.domain import feature_flags
from transcribe_api.domain.decisions import decision_summaries
from transcribe_api.domain.models_recording import (
    Hearing,
    HearingDecision,
    HearingDecisionVersion,
    HearingWorkspace,
    User,
)
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)"
)

USER = UUID("00000000-0000-4000-8000-0000000000a2")
MARKED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def decisions_listed(monkeypatch):
    for name, value in {
        "REDESIGN": "true",
        "DECISION_TAB": "true",
        "HEARING_RECORDS": "true",
        "ENVIRONMENT": "test",
    }.items():
        monkeypatch.setenv(name, value)
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    yield
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def _hearing_with_decision(engine, status: str, *, issued_version: bool = False, **columns) -> UUID:
    if columns.get("ready_workspace_revision") is not None:
        # A mark this release made records the ready_hash it was made for (0037).
        columns.setdefault("ready_hash", "marked")
        columns.setdefault("ready_workspace_hash", columns["ready_hash"])
    with Session(engine) as session:
        if session.get(User, USER) is None:
            session.add(User(id=USER, email="judge@example.test", azure_user_id="oid-judge-542"))
            session.commit()
        hearing = Hearing(user_id=USER, jurisdiction_id=IAC_JURISDICTION_ID, metadata_={}, durable=True)
        session.add(hearing)
        session.flush()
        decision = HearingDecision(
            hearing_id=hearing.id,
            user_id=USER,
            jurisdiction_id=IAC_JURISDICTION_ID,
            template_id=uuid4(),
            template_revision="r1",
            status=status,
            **columns,
        )
        session.add(decision)
        session.flush()
        session.add(
            HearingDecisionVersion(decision_id=decision.id, number=1, user_id=USER, kind="started", content_hash="a")
        )
        if issued_version:
            session.add(
                HearingDecisionVersion(
                    decision_id=decision.id, number=2, user_id=USER, kind="issued", locked=True, content_hash="a"
                )
            )
        session.commit()
        return hearing.id


def test_the_list_reads_a_ready_with_a_later_workspace_save_as_draft(fresh_postgres):
    later = _hearing_with_decision(fresh_postgres, "ready", updated_datetime=MARKED)
    earlier = _hearing_with_decision(fresh_postgres, "ready", updated_datetime=MARKED)
    bare = _hearing_with_decision(fresh_postgres, "ready", updated_datetime=MARKED)
    with Session(fresh_postgres) as session:
        for hearing_id, at in ((later, MARKED + timedelta(seconds=1)), (earlier, MARKED - timedelta(minutes=5))):
            session.add(
                HearingWorkspace(
                    hearing_id=hearing_id, transcript={}, form_data={}, updated_by=USER, updated_datetime=at
                )
            )
        session.commit()
        found = decision_summaries(session, [later, earlier, bare])
    assert [found[h].state for h in (later, earlier, bare)] == ["draft", "ready", "ready"]


def test_the_list_compares_the_workspace_revision_a_ready_mark_checked(fresh_postgres):
    """The revisions decide, whatever the times say (a save gives its time before it commits)."""
    moved = _hearing_with_decision(fresh_postgres, "ready", updated_datetime=MARKED, ready_workspace_revision=3)
    same = _hearing_with_decision(fresh_postgres, "ready", updated_datetime=MARKED, ready_workspace_revision=3)
    with Session(fresh_postgres) as session:
        for hearing_id, at, revision in (
            (moved, MARKED - timedelta(seconds=1), 4),
            (same, MARKED + timedelta(hours=1), 3),
        ):
            session.add(
                HearingWorkspace(
                    hearing_id=hearing_id,
                    transcript={},
                    form_data={},
                    updated_by=USER,
                    updated_datetime=at,
                    revision=revision,
                )
            )
        session.commit()
        found = decision_summaries(session, [moved, same])
    assert (found[moved].state, found[same].state) == ("draft", "ready")


def test_the_list_says_a_version_was_issued_also_after_a_reopen(fresh_postgres):
    reopened = _hearing_with_decision(fresh_postgres, "draft", issued_version=True, version=3)
    never = _hearing_with_decision(fresh_postgres, "draft")
    with Session(fresh_postgres) as session:
        found = decision_summaries(session, [reopened, never])
    assert (found[reopened].has_issued_version, found[never].has_issued_version) == (True, False)

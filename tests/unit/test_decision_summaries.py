"""DIAAT-542, D29 (``decision-9-api-summary-state``): ``decisions.decision_summaries``, the decision state the hearing list reads.

On SQLite with rows written straight to the tables (the store's own routes are ``test_decision_store.py`` and
``test_decision_status.py``): one query for any number of ids; the stored state (``draft``, ``ready``, ``issued``) and the
gaps as of the last write, ``none`` and no count for a hearing with no row; the effective state is never worked out;
with either flag off (and with ``hearing_records`` off in a simulated production) every id is ``none`` and the database
is not asked; no judge text and no ``edits`` or ``quotes`` column is read.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.unit.async_upload_helpers import USER_ID, new_engine
from transcribe_api.domain import feature_flags
from transcribe_api.domain.decisions import NO_WORKSPACE, DecisionSummary, decision_summaries
from transcribe_api.domain.models_recording import Hearing, HearingDecision, HearingDecisionVersion, HearingWorkspace
from transcribe_api.runtime import settings_dictation


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "decision-summaries.db")
    yield engine
    engine.dispose()


def _flags(
    monkeypatch, *, tab: bool = True, records: bool = True, environment: str = "test", agreed: bool = False
) -> None:
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", str(tab).lower())
    monkeypatch.setenv("HEARING_RECORDS", str(records).lower())
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("HEARING_RETENTION_AGREED", str(agreed).lower())
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    _flags(monkeypatch)
    yield
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


def _hearing(engine) -> UUID:
    with Session(engine) as session:
        hearing = Hearing(user_id=USER_ID, jurisdiction_id=IAC_JURISDICTION_ID, metadata_={})
        session.add(hearing)
        session.commit()
        return hearing.id


def _decision(engine, hearing_id: UUID, status: str, gap_count: int | None, **columns) -> None:
    if columns.get("ready_workspace_revision") is not None:
        # A mark this release made records the decision revision it left (0037).
        columns.setdefault("revision", 1)
        columns.setdefault("ready_workspace_mark", columns["revision"])
    with Session(engine) as session:
        session.add(
            HearingDecision(
                hearing_id=hearing_id,
                user_id=USER_ID,
                jurisdiction_id=IAC_JURISDICTION_ID,
                template_id=uuid4(),
                template_revision="r1",
                status=status,
                gap_count=gap_count,
                **columns,
            )
        )
        session.commit()


class Statements:
    def __init__(self, engine):
        self.engine = engine
        self.sql: list[str] = []

    def _record(self, _connection, _cursor, statement, _parameters, _context, _many):
        self.sql.append(statement)

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_):
        event.remove(self.engine, "before_cursor_execute", self._record)


def test_the_three_stored_states_and_the_gaps_of_the_last_write(engine):
    draft, ready, issued = _hearing(engine), _hearing(engine), _hearing(engine)
    _decision(engine, draft, "draft", 3)
    _decision(engine, ready, "ready", 0)
    _decision(engine, issued, "issued", 0, issued_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC))
    with Session(engine) as session:
        found = decision_summaries(session, [draft, ready, issued])
    assert {key: (value.state, value.missing) for key, value in found.items()} == {
        draft: ("draft", 3),
        ready: ("ready", 0),
        issued: ("issued", 0),
    }


def test_a_hearing_with_no_row_is_none_with_no_count(engine):
    bare = _hearing(engine)
    with Session(engine) as session:
        assert decision_summaries(session, [bare]) == {bare: DecisionSummary("none", None, None)}


def test_every_id_asked_about_is_in_the_answer_once(engine):
    one, other = _hearing(engine), _hearing(engine)
    _decision(engine, one, "ready", 0)
    unknown = uuid4()
    with Session(engine) as session:
        found = decision_summaries(session, [one, other, unknown, one])
    assert list(found) == [one, other, unknown]
    assert found[one].state == "ready" and found[other].state == "none" and found[unknown].state == "none"


def test_a_row_whose_gaps_were_never_counted_has_no_count(engine):
    hearing = _hearing(engine)
    _decision(engine, hearing, "draft", None)
    with Session(engine) as session:
        assert decision_summaries(session, [hearing])[hearing].missing is None


def test_the_time_is_the_rows_last_update_and_is_aware(engine):
    hearing = _hearing(engine)
    moment = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)
    _decision(engine, hearing, "draft", 1, updated_datetime=moment)
    with Session(engine) as session:
        assert decision_summaries(session, [hearing])[hearing].updated_at == moment


def test_a_stored_state_the_code_does_not_know_reads_draft_not_blank(engine):
    hearing = _hearing(engine)
    _decision(engine, hearing, "archived", 2)
    with Session(engine) as session:
        assert decision_summaries(session, [hearing])[hearing].state == "draft"


def test_the_stored_state_is_not_the_effective_one(engine):
    """A ``ready`` row with no later workspace save still reads ``ready`` here (BD-decision-9-1): the list does not build a
    document, so a change it cannot see (a legal text list) waits for the decision to be opened."""
    hearing = _hearing(engine)
    _decision(engine, hearing, "ready", 0, ready_hash="0" * 64)
    with Session(engine) as session:
        assert decision_summaries(session, [hearing])[hearing].state == "ready"


def _workspace_saved(engine, hearing_id: UUID, at: datetime, revision: int = 0) -> None:
    with Session(engine) as session:
        session.add(
            HearingWorkspace(
                hearing_id=hearing_id,
                transcript={},
                form_data={},
                updated_by=USER_ID,
                updated_datetime=at,
                revision=revision,
            )
        )
        session.commit()


MARKED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def test_a_ready_whose_workspace_moved_on_from_the_revision_it_checked_reads_draft(engine):
    """DIAAT-542 AC 4.3.3: an answer or dictation saved after the decision was marked ready means it is no longer ready.
    The revisions decide, whatever the times say: a save gives its time before it commits, so one that overlapped the
    mark can be earlier than it."""
    moved, same, none_then = _hearing(engine), _hearing(engine), _hearing(engine)
    _decision(engine, moved, "ready", 0, updated_datetime=MARKED, ready_workspace_revision=3)
    _decision(engine, same, "ready", 0, updated_datetime=MARKED, ready_workspace_revision=3)
    _decision(engine, none_then, "ready", 0, updated_datetime=MARKED, ready_workspace_revision=NO_WORKSPACE)
    _workspace_saved(engine, moved, MARKED - timedelta(seconds=1), revision=4)
    _workspace_saved(engine, same, MARKED + timedelta(hours=1), revision=3)
    _workspace_saved(engine, none_then, MARKED - timedelta(seconds=1), revision=0)
    with Session(engine) as session:
        found = decision_summaries(session, [moved, same, none_then])
    assert [found[h].state for h in (moved, same, none_then)] == ["draft", "ready", "draft"]


def test_a_ready_whose_workspace_was_cleared_since_reads_draft(engine):
    """Copilot review (DIAAT-542): the mark checked a workspace that has gone, so the decision is no longer what was
    marked. A mark from before 0036 has no revision to compare, and stays as stored."""
    cleared, legacy = _hearing(engine), _hearing(engine)
    _decision(engine, cleared, "ready", 0, updated_datetime=MARKED, ready_workspace_revision=3)
    _decision(engine, legacy, "ready", 0, updated_datetime=MARKED)
    with Session(engine) as session:
        found = decision_summaries(session, [cleared, legacy])
    assert (found[cleared].state, found[legacy].state) == ("draft", "ready")


def test_a_ready_marked_again_by_a_pod_from_before_0036_is_read_by_the_times(engine):
    """Copilot review (DIAAT-542): during a rolling deploy an older pod marks the decision ready again without writing
    the revision, so the one recorded for the earlier mark is not this mark's; the list reads it by the times."""
    hearing = _hearing(engine)
    _decision(
        engine,
        hearing,
        "ready",
        0,
        updated_datetime=MARKED,
        ready_workspace_revision=3,
        # The older pod's mark was a later write: the revision moved on from the one the mark recorded.
        revision=2,
        ready_workspace_mark=1,
    )
    _workspace_saved(engine, hearing, MARKED - timedelta(minutes=5), revision=4)
    with Session(engine) as session:
        assert decision_summaries(session, [hearing])[hearing].state == "ready"


def test_a_ready_marked_with_no_workspace_and_none_since_reads_ready(engine):
    hearing = _hearing(engine)
    _decision(engine, hearing, "ready", 0, updated_datetime=MARKED, ready_workspace_revision=NO_WORKSPACE)
    with Session(engine) as session:
        assert decision_summaries(session, [hearing])[hearing].state == "ready"


def test_a_ready_marked_before_0036_reads_draft_when_its_workspace_was_saved_after_it(engine):
    """No revision was recorded: the list falls back to the times."""
    later, earlier = _hearing(engine), _hearing(engine)
    _decision(engine, later, "ready", 0, updated_datetime=MARKED)
    _decision(engine, earlier, "ready", 0, updated_datetime=MARKED)
    _workspace_saved(engine, later, MARKED + timedelta(seconds=1))
    _workspace_saved(engine, earlier, MARKED - timedelta(minutes=5))
    with Session(engine) as session:
        found = decision_summaries(session, [later, earlier])
    assert (found[later].state, found[earlier].state) == ("draft", "ready")


def test_a_later_workspace_save_never_changes_draft_or_issued(engine):
    draft, issued = _hearing(engine), _hearing(engine)
    _decision(engine, draft, "draft", 1, updated_datetime=MARKED)
    _decision(engine, issued, "issued", 0, updated_datetime=MARKED, issued_at=MARKED)
    for hearing in (draft, issued):
        _workspace_saved(engine, hearing, MARKED + timedelta(hours=1))
    with Session(engine) as session:
        found = decision_summaries(session, [draft, issued])
    assert (found[draft].state, found[issued].state) == ("draft", "issued")


def test_two_hundred_ids_are_one_query(engine):
    hearings = [_hearing(engine) for _ in range(5)]
    for number, hearing in enumerate(hearings):
        _decision(engine, hearing, ("draft", "ready", "issued")[number % 3], number)
    ids = hearings + [uuid4() for _ in range(195)]
    with Session(engine) as session, Statements(engine) as statements:
        found = decision_summaries(session, ids)
    assert len(found) == 200
    assert len(statements.sql) == 1, statements.sql
    assert [found[hearing].missing for hearing in hearings] == [0, 1, 2, 3, 4]


def test_no_ids_is_no_query(engine):
    with Session(engine) as session, Statements(engine) as statements:
        assert decision_summaries(session, []) == {}
    assert statements.sql == []


def test_only_the_four_columns_of_the_list_are_read(engine):
    hearing = _hearing(engine)
    _decision(engine, hearing, "draft", 1, edits={"box": {"paragraphs": [{"text": "A judge's words"}]}})
    with Session(engine) as session, Statements(engine) as statements:
        decision_summaries(session, [hearing])
    (sql,) = statements.sql
    selected = sql.split(" FROM ")[0].lower()
    assert "edits" not in selected and "quotes" not in selected
    for column in ("hearing_id", "status", "gap_count", "updated_datetime"):
        assert column in selected


@pytest.mark.parametrize(
    "flags",
    [
        {"tab": False},
        {"records": False},
        {"tab": False, "records": False},
        {"environment": "production"},  # the retention guard of D38: hearing_records does nothing there
        {"environment": ""},  # an environment that was never set counts as production
    ],
)
def test_with_a_flag_off_every_id_is_none_and_nothing_is_queried(engine, monkeypatch, flags):
    hearing = _hearing(engine)
    _decision(engine, hearing, "issued", 0)
    _flags(monkeypatch, **flags)
    with Session(engine) as session, Statements(engine) as statements:
        found = decision_summaries(session, [hearing])
    assert found == {hearing: DecisionSummary("none", None, None)}
    assert statements.sql == []


def test_production_with_the_retention_rule_agreed_reads_the_rows(engine, monkeypatch):
    hearing = _hearing(engine)
    _decision(engine, hearing, "ready", 0)
    _flags(monkeypatch, environment="production", agreed=True)
    with Session(engine) as session:
        assert decision_summaries(session, [hearing])[hearing].state == "ready"


def test_the_function_is_read_only(engine):
    hearing = _hearing(engine)
    _decision(engine, hearing, "ready", 0)
    with Session(engine) as session:
        decision_summaries(session, [hearing])
        assert not session.new and not session.dirty and not session.deleted


def test_has_issued_version_stays_true_after_a_reopen(engine):
    """DIAAT-542: a reopened decision is a draft that keeps its issued version, so the list's delete can warn that it goes
    too."""
    reopened, never = _hearing(engine), _hearing(engine)
    _decision(engine, reopened, "draft", 0, version=4)
    _decision(engine, never, "draft", 0, version=2)
    with Session(engine) as session:
        (decision,) = session.exec(select(HearingDecision).where(HearingDecision.hearing_id == reopened)).all()
        session.add(
            HearingDecisionVersion(
                decision_id=decision.id, number=3, user_id=USER_ID, kind="issued", locked=True, content_hash="a"
            )
        )
        session.commit()
        found = decision_summaries(session, [reopened, never])
    assert (found[reopened].state, found[reopened].has_issued_version) == ("draft", True)
    assert found[never].has_issued_version is False

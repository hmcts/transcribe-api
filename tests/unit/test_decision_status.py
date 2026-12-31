"""DIAAT-562, DIAAT-542 (D3, D28, D40, DA-13): the one server-side status rule for a stored decision
(``domain/decisions.set_status``, ``POST /api/decisions/{hearing_id}/status``).

Every ``(stored status, effective state, request)`` with its result and audit row; ready needs no gaps; issued needs ready
and the pinned template file; ready and back to draft make no version of their own (saving never does: the judge makes one,
DIAAT-543); issuing adds a locked version; reopen keeps the issued version byte for byte and adds N+1; a stale ``version`` is 409 with
the current document; an issued decision is read from its locked snapshot only; no code path updates a locked version; the
audit rows and the History hold no judge text; both flags (and the production guard) hold every route off.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import event
from sqlalchemy import update as sa_update
from sqlmodel import Session, select

from tests.unit import test_decision_store as store
from tests.unit.test_decision_store import (
    OCTET,
    SAID,
    _all_audit,
    dictated_tag,
    get,
    make_hearing,
    put,
    revision_of,
    rows,
    set_workspace,
    stored_row,
)
from tests.unit.test_jurisdiction_templates_api import VALUES, complete
from transcribe_api.api import routes_decision
from transcribe_api.domain import decisions, feature_flags, hearings, job_history
from transcribe_api.domain.models_dictation import AuditLog, JurisdictionTemplate, TemplateFile
from transcribe_api.domain.models_recording import Hearing, HearingDecision, HearingDecisionVersion, HearingWorkspace
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.real_jurisdictions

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


def status(client, hearing_id, to: str, version: int | None):
    body: dict = {"to": to}
    if version is not None:
        body["version"] = version
    return client.post(f"/api/decisions/{hearing_id}/status", content=json.dumps(body), headers=OCTET)


def versions(engine) -> list[HearingDecisionVersion]:
    with Session(engine) as session:
        return list(session.exec(select(HearingDecisionVersion).order_by(HearingDecisionVersion.number)).all())


def decision_audit(engine) -> list[AuditLog]:
    return [
        row
        for row in _all_audit(engine)
        if row.event_type.startswith("decision.") and row.event_type != "decision.export"
    ]


@pytest.fixture
def complete_hearing(judge, template, jurisdiction_db, et):
    """A hearing with every answer, dictation and notes, its decision started (version 1)."""
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert put(judge, hearing_id).status_code == 201
    return hearing_id


@pytest.fixture
def incomplete_hearing(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, values={k: v for k, v in VALUES.items() if k != "Party1"})
    assert put(judge, hearing_id).status_code == 201
    return hearing_id


# --- ready ------------------------------------------------------------------------------------------------------------------


def test_ready_needs_no_gaps_and_the_refusal_lists_them(judge, incomplete_hearing, jurisdiction_db):
    response = status(judge, incomplete_hearing, "ready", 1)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "decision_not_ready"
    assert {(g["tag"], g["kind"]) for g in detail["gaps"]} == {("Party1", "question")}
    assert stored_row(jurisdiction_db, incomplete_hearing).status == "draft"
    assert len(versions(jurisdiction_db)) == 1
    assert decision_audit(jurisdiction_db) == []


def test_marking_ready_with_nothing_changed_since_the_kept_version_writes_no_version_but_a_hash_and_one_audit_row(
    judge, complete_hearing, jurisdiction_db
):
    """DIAAT-543: a status alone makes no version. The newest version is kept (started) and the content is the same, so
    the mark is the row's status, hash and token only."""
    response = status(judge, complete_hearing, "ready", 1)

    assert response.status_code == 200, response.text
    document = response.json()
    assert (document["state"], document["version"], document["issued_at"]) == ("ready", 2, None)
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.version, row.revision, row.gap_count) == ("ready", 1, 2, 0)
    assert row.ready_hash is not None and len(row.ready_hash) == 64
    (only,) = versions(jurisdiction_db)
    assert (only.number, only.kind, only.summary) == (1, "started", ["Started the decision"]) or only.kind == "started"
    assert only.content_hash == row.ready_hash
    (audit,) = decision_audit(jurisdiction_db)
    assert (audit.event_type, audit.object_type, audit.object_id) == (
        "decision.ready",
        "hearing",
        str(complete_hearing),
    )
    assert audit.detail == {"from": "draft", "to": "ready", "version": 1, "gap_count": 0}
    assert response.headers["Cache-Control"] == "no-store"


def _save_workspace_again(session: Session, hearing_id: UUID, at: datetime) -> None:
    """A workspace save as ``save_workspace`` writes it: the revision goes up by one, with the time given (a save gives
    its time before it commits, so it can be earlier than a ready mark it overlapped). Not committed here."""
    session.execute(
        sa_update(HearingWorkspace)
        .where(HearingWorkspace.hearing_id == hearing_id)
        .values(revision=HearingWorkspace.revision + 1, updated_datetime=at)
    )


def _listed(jurisdiction_db, hearing_id: UUID) -> str:
    with Session(jurisdiction_db) as session:
        return decisions.decision_summaries(session, [hearing_id])[hearing_id].state


def test_a_ready_mark_records_the_workspace_revision_it_checked(judge, complete_hearing, jurisdiction_db):
    with Session(jurisdiction_db) as session:
        revision = session.get(HearingWorkspace, complete_hearing).revision

    status(judge, complete_hearing, "ready", 1)

    assert stored_row(jurisdiction_db, complete_hearing).ready_workspace_revision == revision
    assert _listed(jurisdiction_db, complete_hearing) == "ready"


def test_marking_ready_again_after_a_workspace_save_that_changed_nothing_puts_the_list_right(
    judge, complete_hearing, jurisdiction_db
):
    """DIAAT-542: a workspace saved after the ready mark makes the list say drafting even when nothing in the decision
    changed; marking ready again records the revision it checked (no version, the same token), so the list says ready."""
    status(judge, complete_hearing, "ready", 1)
    with Session(jurisdiction_db) as session:
        _save_workspace_again(session, complete_hearing, datetime.now(UTC))
        session.commit()
    assert _listed(jurisdiction_db, complete_hearing) == "draft"

    again = status(judge, complete_hearing, "ready", 2)

    assert (again.status_code, again.json()["state"], again.json()["version"]) == (200, "ready", 2)
    assert len(versions(jurisdiction_db)) == 1
    assert _listed(jurisdiction_db, complete_hearing) == "ready"


def test_marking_ready_again_answers_with_the_decision_as_it_held_it_not_a_save_made_after(
    judge, complete_hearing, jurisdiction_db
):
    """Copilot review: the answer is made before the commit lets the row go. A save another tab makes right after it (with
    the same token: marking ready again raises none) is not read into it, so the page never gets that save's token with
    this text and cannot overwrite it."""
    from sqlmodel import Session as ModelSession

    status(judge, complete_hearing, "ready", 1)
    with Session(jurisdiction_db) as session:
        _save_workspace_again(session, complete_hearing, datetime.now(UTC))
        session.commit()
    saved_since = []

    def another_tab_saves(session):
        if saved_since:
            return
        saved_since.append(True)
        with Session(jurisdiction_db) as other:
            other.execute(
                sa_update(HearingDecision)
                .where(HearingDecision.hearing_id == complete_hearing)
                .values(revision=HearingDecision.revision + 1)
            )
            other.commit()

    event.listen(ModelSession, "after_commit", another_tab_saves)
    try:
        again = status(judge, complete_hearing, "ready", 2)
    finally:
        event.remove(ModelSession, "after_commit", another_tab_saves)

    assert again.status_code == 200, again.text
    assert again.json()["version"] == 2  # the decision as this request held it
    assert (
        stored_row(jurisdiction_db, complete_hearing).revision == 3
    )  # the other tab's save, which a save on 2 is refused by


def test_marking_ready_again_records_the_mark_again_after_an_older_pods_write(judge, complete_hearing, jurisdiction_db):
    """Copilot review (DIAAT-542): a pod from before 0036 wrote the decision since the mark (taking it to draft and marking
    it ready again with the same content), raising ``revision`` but not the recorded workspace revision; the list reads
    that by the times, and marking ready again records both for the decision as it is now."""
    status(judge, complete_hearing, "ready", 1)
    assert stored_row(jurisdiction_db, complete_hearing).ready_workspace_mark == 2
    with Session(jurisdiction_db) as session:
        session.execute(
            sa_update(HearingDecision)
            .where(HearingDecision.hearing_id == complete_hearing)
            .values(revision=HearingDecision.revision + 2)
        )
        session.commit()

    again = status(judge, complete_hearing, "ready", 4)

    assert again.status_code == 200, again.text
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.ready_workspace_mark, row.revision) == (4, 4)
    assert _listed(jurisdiction_db, complete_hearing) == "ready"


def test_a_write_that_keeps_the_decision_ready_carries_the_ready_mark_forward(
    judge, complete_hearing, template, jurisdiction_db, as_admin
):
    """Copilot review (DIAAT-542): a write that leaves the decision ready (here the template pin moving, at an edit) raises
    ``revision``; the mark moves with it, so the list still trusts the workspace revision the ready mark checked, and a
    Details save made before that write still reads drafting (by the times alone it would read ready)."""
    status(judge, complete_hearing, "ready", 1)
    with Session(jurisdiction_db) as session:
        _save_workspace_again(session, complete_hearing, datetime.now(UTC) - timedelta(hours=1))
        session.commit()
    assert _listed(jurisdiction_db, complete_hearing) == "draft"
    _hearing_on_a_new_template_version(judge, template, jurisdiction_db, as_admin, complete_hearing)

    moved = judge.put(
        f"/api/decisions/{complete_hearing}/blocks/{dictated_tag(template)}",
        content=json.dumps({"paragraphs": ["Mine."], "version": 2}),
        headers=store.OCTET,
    )

    assert moved.status_code == 409, moved.text  # the pin moved first, the decision still ready
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.revision, row.ready_workspace_mark) == ("ready", 3, 3)
    assert _listed(jurisdiction_db, complete_hearing) == "draft"


def test_a_workspace_cleared_after_the_ready_mark_reads_drafting(judge, complete_hearing, jurisdiction_db):
    """Copilot review (DIAAT-542): clearing the workspace removes the answers the mark checked, so the list says
    drafting; and the decision can't be marked ready again until they are filled in."""
    status(judge, complete_hearing, "ready", 1)
    with Session(jurisdiction_db) as session:
        assert hearings.delete_workspace(session, complete_hearing)

    assert _listed(jurisdiction_db, complete_hearing) == "draft"
    again = status(judge, complete_hearing, "ready", 2)
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "decision_not_ready")
    assert _listed(jurisdiction_db, complete_hearing) == "draft"


def _a_save_lands_while_it_builds(monkeypatch, hearing_id: UUID) -> None:
    """A workspace save that commits after the status change read the workspace, timed before the change (it took its
    time before committing): the change never checked it."""
    build = decisions._build
    early = datetime.now(UTC) - timedelta(hours=1)

    def build_while_a_save_lands(session, *args, **kwargs):
        built = build(session, *args, **kwargs)
        _save_workspace_again(session, hearing_id, early)
        return built

    monkeypatch.setattr(decisions, "_build", build_while_a_save_lands)


def test_a_workspace_save_overlapping_the_ready_mark_still_reads_drafting(
    judge, complete_hearing, jurisdiction_db, monkeypatch
):
    """Copilot review (DIAAT-542): the save's time is earlier than the mark, so comparing times would read ``ready``;
    its revision is not the one the mark checked, so the list says drafting."""
    _a_save_lands_while_it_builds(monkeypatch, complete_hearing)

    assert status(judge, complete_hearing, "ready", 1).status_code == 200

    assert stored_row(jurisdiction_db, complete_hearing).status == "ready"
    assert _listed(jurisdiction_db, complete_hearing) == "draft"


def test_marking_ready_again_never_hides_a_workspace_save_made_while_it_built(
    judge, complete_hearing, jurisdiction_db, monkeypatch
):
    status(judge, complete_hearing, "ready", 1)
    with Session(jurisdiction_db) as session:
        _save_workspace_again(session, complete_hearing, datetime.now(UTC))
        session.commit()
    _a_save_lands_while_it_builds(monkeypatch, complete_hearing)

    assert status(judge, complete_hearing, "ready", 2).status_code == 200

    assert _listed(jurisdiction_db, complete_hearing) == "draft"


def test_marking_ready_again_records_the_revision_on_a_decision_marked_before_0036(
    judge, complete_hearing, jurisdiction_db
):
    status(judge, complete_hearing, "ready", 1)
    with Session(jurisdiction_db) as session:
        session.execute(
            sa_update(HearingDecision)
            .where(HearingDecision.hearing_id == complete_hearing)
            .values(ready_workspace_revision=None)
        )
        session.commit()
        revision = session.get(HearingWorkspace, complete_hearing).revision

    assert status(judge, complete_hearing, "ready", 2).status_code == 200

    assert stored_row(jurisdiction_db, complete_hearing).ready_workspace_revision == revision


def test_marking_ready_again_with_no_later_workspace_save_moves_nothing(judge, complete_hearing, jurisdiction_db):
    status(judge, complete_hearing, "ready", 1)
    before = stored_row(jurisdiction_db, complete_hearing)

    assert status(judge, complete_hearing, "ready", 2).status_code == 200

    after = stored_row(jurisdiction_db, complete_hearing)
    assert (after.updated_datetime, after.ready_workspace_revision) == (
        before.updated_datetime,
        before.ready_workspace_revision,
    )


def test_marking_ready_again_is_a_no_op(judge, complete_hearing, jurisdiction_db):
    status(judge, complete_hearing, "ready", 1)

    again = status(judge, complete_hearing, "ready", 2)

    assert again.status_code == 200
    assert (again.json()["state"], again.json()["version"]) == ("ready", 2)
    assert len(versions(jurisdiction_db)) == 1
    assert len(decision_audit(jurisdiction_db)) == 1


def test_an_edit_after_ready_reads_back_draft_and_issuing_is_then_409(judge, complete_hearing, jurisdiction_db):
    status(judge, complete_hearing, "ready", 1)
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "Someone Else"})

    read = get(judge, complete_hearing).json()
    refused = status(judge, complete_hearing, "issued", 2)

    assert read["state"] == "draft"
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_not_ready")
    assert refused.json()["detail"]["gaps"] == []  # nothing is missing: it simply is not marked ready any more
    assert stored_row(jurisdiction_db, complete_hearing).status == "ready"
    assert len(versions(jurisdiction_db)) == 1


def test_a_ready_that_has_changed_can_be_marked_ready_again_with_the_new_hash(judge, complete_hearing, jurisdiction_db):
    status(judge, complete_hearing, "ready", 1)
    old_hash = stored_row(jurisdiction_db, complete_hearing).ready_hash
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "Someone Else"})

    response = status(judge, complete_hearing, "ready", 2)

    assert (response.status_code, response.json()["state"], response.json()["version"]) == (200, "ready", 3)
    assert stored_row(jurisdiction_db, complete_hearing).ready_hash != old_hash
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == ["decision.ready", "decision.ready"]


# --- back to draft ------------------------------------------------------------------------------------------------------------


def test_back_to_draft_from_ready_with_nothing_changed_clears_the_mark_and_writes_no_version_or_audit_row(
    judge, complete_hearing, jurisdiction_db
):
    """DIAAT-543: a status alone makes no version; the token still moves."""
    status(judge, complete_hearing, "ready", 1)

    response = status(judge, complete_hearing, "draft", 2)

    assert (response.status_code, response.json()["state"], response.json()["version"]) == (200, "draft", 3)
    assert response.json()["has_issued_version"] is False  # never issued (DIAAT-542)
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.ready_hash, row.version) == ("draft", None, 1)
    assert [v.kind for v in versions(jurisdiction_db)] == ["started"]
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == ["decision.ready"]


def test_back_to_draft_from_ready_works_when_the_template_is_no_longer_available_and_adds_no_version(
    judge, complete_hearing, template, jurisdiction_db
):
    status(judge, complete_hearing, "ready", 1)
    sha = _sha_of(jurisdiction_db, template)
    with Session(jurisdiction_db) as session:
        session.delete(session.get(JurisdictionTemplate, UUID(template["id"])))
        session.commit()
    _forget_file(jurisdiction_db, sha)

    response = status(judge, complete_hearing, "draft", 2)

    assert (response.status_code, response.json()["state"], response.json()["version"]) == (200, "draft", 3)
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.ready_hash, row.gap_count, row.version) == ("draft", None, 0, 1)
    # the last version's content is kept: the same hash, so no version is added for the status alone
    assert [v.kind for v in versions(jurisdiction_db)] == ["started"]
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == ["decision.ready"]


def test_a_draft_to_draft_is_a_no_op(judge, complete_hearing, jurisdiction_db):
    response = status(judge, complete_hearing, "draft", 1)

    assert (response.status_code, response.json()["state"], response.json()["version"]) == (200, "draft", 1)
    assert len(versions(jurisdiction_db)) == 1


def test_a_stored_ready_that_has_changed_goes_back_to_draft_in_the_row(judge, complete_hearing, jurisdiction_db):
    status(judge, complete_hearing, "ready", 1)
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "Someone Else"})

    response = status(judge, complete_hearing, "draft", 2)

    assert response.status_code == 200
    assert stored_row(jurisdiction_db, complete_hearing).status == "draft"


# --- issued ---------------------------------------------------------------------------------------------------------------------


def test_issue_from_draft_is_409(judge, complete_hearing, jurisdiction_db):
    response = status(judge, complete_hearing, "issued", 1)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "decision_not_ready")
    assert stored_row(jurisdiction_db, complete_hearing).status == "draft"
    assert decision_audit(jurisdiction_db) == []


def issue(client, hearing_id) -> dict:
    assert status(client, hearing_id, "ready", 1).status_code == 200
    response = status(client, hearing_id, "issued", 2)
    assert response.status_code == 200, response.text
    return response.json()


def test_issuing_adds_a_locked_version_the_time_and_one_audit_row(judge, complete_hearing, jurisdiction_db):
    document = issue(judge, complete_hearing)

    assert (document["state"], document["version"]) == ("issued", 3)
    assert document["issued_at"] is not None
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.version, row.issued_at is not None) == ("issued", 2, True)
    assert [v.kind for v in versions(jurisdiction_db)] == ["started", "issued"]  # ready made none of its own
    locked = versions(jurisdiction_db)[-1]
    assert (locked.number, locked.kind, locked.locked) == (2, "issued", True)
    assert locked.summary == ["Marked as issued. This version is locked."]
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == ["decision.ready", "decision.issue"]
    issue_row = decision_audit(jurisdiction_db)[-1]
    assert issue_row.detail == {"from": "ready", "to": "issued", "version": 2, "gap_count": 0}


def test_an_issued_decision_cannot_be_marked_ready_and_issuing_again_is_a_no_op(
    judge, complete_hearing, jurisdiction_db
):
    issue(judge, complete_hearing)

    again = status(judge, complete_hearing, "issued", 3)
    ready = status(judge, complete_hearing, "ready", 3)

    assert (again.status_code, again.json()["state"], again.json()["version"]) == (200, "issued", 3)
    assert (ready.status_code, ready.json()["detail"]["code"]) == (409, "decision_issued")
    assert len(versions(jurisdiction_db)) == 2


def test_issue_with_the_template_file_gone_is_409_template_file_missing(
    judge, complete_hearing, template, jurisdiction_db
):
    status(judge, complete_hearing, "ready", 1)
    sha = _sha_of(jurisdiction_db, template)
    _forget_file(jurisdiction_db, sha)

    response = status(judge, complete_hearing, "issued", 2)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "template_file_missing")
    assert stored_row(jurisdiction_db, complete_hearing).status == "ready"
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == ["decision.ready"]


def _sha_of(engine, template: dict) -> str:
    with Session(engine) as session:
        return session.get(JurisdictionTemplate, UUID(template["id"])).sha256


def _forget_file(engine, sha: str) -> None:
    with Session(engine) as session:
        for kept in session.exec(select(TemplateFile).where(TemplateFile.sha256 == sha)).all():
            session.delete(kept)
        session.commit()


def test_the_template_file_is_kept_for_a_template_an_admin_saved(template, jurisdiction_db):
    """The issue check reads the file by its hash: the saved template has it (the fixtures are not trivially passing)."""
    with Session(jurisdiction_db) as session:
        assert session.get(TemplateFile, _sha_of(jurisdiction_db, template)) is not None


def test_an_issued_decision_reads_from_its_snapshot_not_from_the_hearings_live_data(
    judge, complete_hearing, template, jurisdiction_db, as_admin
):
    issued = issue(judge, complete_hearing)
    tag = dictated_tag(template)

    set_workspace(
        jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "Changed After"}, said="Said after issue."
    )
    as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, stage="draft"))
    read = get(judge, complete_hearing).json()

    assert read["state"] == "issued"
    assert read["blocks"] == issued["blocks"]
    assert [p["text"] for p in read["blocks"]["Party1"]["paragraphs"]] == ["A Smith"]
    assert SAID in [p["text"] for p in read["blocks"][tag]["paragraphs"]]
    assert (read["issued_at"], read["version"]) == (issued["issued_at"], 3)
    assert read["layout"] != []  # the layout is the issued template file's, found by its hash


def test_an_issued_decision_still_reads_when_its_template_file_is_gone_but_cannot_be_downloaded(
    judge, complete_hearing, template, jurisdiction_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    issue(judge, complete_hearing)
    downloaded = get(judge, complete_hearing, "/document")
    assert downloaded.status_code == 200
    _forget_file(jurisdiction_db, _sha_of(jurisdiction_db, template))

    read = get(judge, complete_hearing)
    refused = get(judge, complete_hearing, "/document")

    assert read.status_code == 200 and read.json()["state"] == "issued" and read.json()["layout"] == []
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "template_file_missing")


def test_an_issued_decisions_file_is_made_from_its_snapshot(
    judge, complete_hearing, template, jurisdiction_db, tmp_path, monkeypatch
):
    from tests.unit.template_docx import document_text

    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    issue(judge, complete_hearing)
    before = document_text(get(judge, complete_hearing, "/document").content)
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "Changed After"})

    after = document_text(get(judge, complete_hearing, "/document").content)

    assert after == before
    assert any("A Smith" in line for line in after)
    assert not any("Changed After" in line for line in after)


# --- reopen (DA-13, provisional: D28) -----------------------------------------------------------------------------------------


def test_reopen_keeps_the_issued_version_byte_identical_and_makes_n_plus_1(judge, complete_hearing, jurisdiction_db):
    issue(judge, complete_hearing)
    issued_before = _version_dump(jurisdiction_db, 2)

    response = status(judge, complete_hearing, "draft", 3)

    assert response.status_code == 200, response.text
    document = response.json()
    assert (document["state"], document["version"], document["issued_at"]) == ("draft", 4, None)
    assert _version_dump(jurisdiction_db, 2) == issued_before  # byte for byte
    assert _version_dump(jurisdiction_db, 2)["locked"] is True
    new = versions(jurisdiction_db)[-1]
    assert (new.number, new.kind, new.locked, new.summary) == (
        3,
        "reopened",
        False,
        ["Made a new version of the issued decision"],
    )
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.version, row.revision, row.ready_hash, row.issued_at) == ("draft", 3, 4, None, None)
    audit = decision_audit(jurisdiction_db)[-1]
    assert audit.event_type == "decision.reopen"
    assert audit.detail == {"from": "issued", "to": "draft", "version": 3, "gap_count": 0}


def test_viewing_any_version_says_whether_the_decision_has_an_issued_version(judge, complete_hearing):
    """DIAAT-542: ``GET /versions/{n}`` carries the decision's flag, as the live read does."""
    assert get(judge, complete_hearing, "/versions/1").json()["has_issued_version"] is False
    issue(judge, complete_hearing)
    for number in (1, 2):
        assert get(judge, complete_hearing, f"/versions/{number}").json()["has_issued_version"] is True


def test_the_document_says_a_version_was_issued_while_issued_and_after_a_reopen(
    judge, complete_hearing, jurisdiction_db
):
    """DIAAT-542: ``has_issued_version`` lets a delete warn that an issued decision goes too, also once the decision is a draft
    again after "Make a new version"."""
    assert get(judge, complete_hearing).json()["has_issued_version"] is False
    issued = issue(judge, complete_hearing)
    assert issued["has_issued_version"] is True
    assert get(judge, complete_hearing).json()["has_issued_version"] is True

    reopened = status(judge, complete_hearing, "draft", issued["version"]).json()

    assert (reopened["state"], reopened["has_issued_version"]) == ("draft", True)
    assert get(judge, complete_hearing).json()["has_issued_version"] is True


def _version_dump(engine, number: int) -> dict:
    with Session(engine) as session:
        row = session.exec(select(HearingDecisionVersion).where(HearingDecisionVersion.number == number)).one()
        return json.loads(json.dumps(row.model_dump(mode="json"), sort_keys=True))


def test_after_a_reopen_the_decision_is_a_draft_that_can_be_marked_ready_and_issued_again(
    judge, complete_hearing, jurisdiction_db
):
    issue(judge, complete_hearing)
    status(judge, complete_hearing, "draft", 3)
    assert get(judge, complete_hearing).json()["state"] == "draft"

    assert status(judge, complete_hearing, "ready", 4).status_code == 200
    second = status(judge, complete_hearing, "issued", 5)

    assert (second.status_code, second.json()["version"]) == (200, 6)
    # started, issued, reopened (the ready mark is written into it), issued again
    assert [(v.number, v.kind, v.locked) for v in versions(jurisdiction_db)] == [
        (1, "started", False),
        (2, "issued", True),
        (3, "reopened", False),
        (4, "issued", True),
    ]


def test_a_reopen_works_even_when_the_template_is_no_longer_available(
    judge, complete_hearing, template, jurisdiction_db
):
    issue(judge, complete_hearing)
    with Session(jurisdiction_db) as session:
        session.delete(session.get(JurisdictionTemplate, UUID(template["id"])))
        session.commit()
    _forget_file(jurisdiction_db, _sha_of_snapshot(jurisdiction_db))

    response = status(judge, complete_hearing, "draft", 3)

    assert (response.status_code, response.json()["state"], response.json()["version"]) == (200, "draft", 4)
    assert response.json()["has_issued_version"] is True  # the fallback copy keeps the flag too (DIAAT-542)


def _sha_of_snapshot(engine) -> str:
    return versions(engine)[-1].snapshot["template"]["sha256"]


# --- the version token and the lock ---------------------------------------------------------------------------------------------


def test_a_stale_version_is_409_with_the_current_document_and_nothing_is_written(
    judge, complete_hearing, jurisdiction_db
):
    status(judge, complete_hearing, "ready", 1)

    response = status(judge, complete_hearing, "draft", 1)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "decision_changed"
    assert (detail["document"]["state"], detail["document"]["version"]) == ("ready", 2)
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.revision) == ("ready", 2)
    assert len(versions(jurisdiction_db)) == 1


def test_two_writers_cannot_both_succeed_the_second_is_409_decision_changed(
    judge, complete_hearing, template, jurisdiction_db, monkeypatch
):
    """The write is a compare-and-set on ``revision``: if another write lands between the read and the write, nothing is
    written and the answer is 409 with the current document. Every write raises the revision (0034), so the other tab's
    does too."""
    real_build = decisions._build
    written = []

    def built_while_another_tab_writes(*args, **kwargs):
        built = real_build(*args, **kwargs)
        if not written:  # once: the other tab's write lands between our read and our write
            written.append(True)
            with Session(jurisdiction_db) as other:
                row = other.exec(select(HearingDecision)).one()
                row.version = row.revision = 2
                other.add(row)
                other.add(
                    HearingDecisionVersion(
                        decision_id=row.id, number=2, user_id=row.user_id, kind="draft", content_hash="0" * 64
                    )
                )
                other.commit()
        return built

    monkeypatch.setattr(decisions, "_build", built_while_another_tab_writes)

    response = status(judge, complete_hearing, "ready", 1)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "decision_changed")
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.version) == ("draft", 2)  # the other writer's, not ours
    assert decision_audit(jurisdiction_db) == []


def _after_the_read(monkeypatch, other_write):
    """Run ``other_write(session)`` once, in another session, after ``set_status`` has built the document and before it writes."""
    real_build = decisions._build
    done = []

    def built(*args, **kwargs):
        result = real_build(*args, **kwargs)
        if not done:
            done.append(True)
            other_write()
        return result

    monkeypatch.setattr(decisions, "_build", built)


def test_the_compare_and_set_writes_nothing_when_the_version_moved_after_the_read(
    judge, complete_hearing, jurisdiction_db, monkeypatch
):
    """The row's version is bumped between the read and the update: the update matches no row (rowcount 0), no version is
    added, nothing is audited, and the answer is 409 with the current document."""

    def bump():
        with Session(jurisdiction_db) as other:
            row = other.exec(select(HearingDecision)).one()
            row.version = row.revision = 2  # every write raises both (the token is ``revision``, 0034)
            other.add(row)
            other.commit()

    _after_the_read(monkeypatch, bump)

    response = status(judge, complete_hearing, "ready", 1)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "decision_changed")
    assert response.json()["detail"]["document"]["version"] == 2
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.version, row.ready_hash) == ("draft", 2, None)
    assert [v.number for v in versions(jurisdiction_db)] == [1]
    assert decision_audit(jurisdiction_db) == []


def test_a_version_number_taken_between_the_read_and_the_commit_is_409_and_nothing_is_kept(
    judge, complete_hearing, jurisdiction_db, monkeypatch
):
    """The issue's update matches (the row's revision has not moved) but another writer has made version 2: the unique
    (decision_id, number) refuses ours at the commit, which is rolled back whole and answered 409. (An issue, because a
    ready with nothing changed adds no version.)"""
    assert status(judge, complete_hearing, "ready", 1).status_code == 200

    def take_the_number():
        with Session(jurisdiction_db) as other:
            row = other.exec(select(HearingDecision)).one()
            other.add(
                HearingDecisionVersion(
                    decision_id=row.id, number=2, user_id=row.user_id, kind="draft", content_hash="0" * 64
                )
            )
            other.commit()

    _after_the_read(monkeypatch, take_the_number)

    response = status(judge, complete_hearing, "issued", 2)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "decision_changed")
    row = stored_row(jurisdiction_db, complete_hearing)
    # our update rolled back with the commit
    assert (row.status, row.version, row.revision, row.issued_at) == ("ready", 1, 2, None)
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "draft")]
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == ["decision.ready"]


def test_a_status_for_a_hearing_with_no_stored_decision_is_404_no_decision(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)

    response = status(judge, hearing_id, "ready", 1)

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "no_decision")
    assert rows(jurisdiction_db) == (0, 0)


@pytest.mark.parametrize(
    "body",
    [
        {"to": "finished", "version": 1},
        {"to": "ready"},
        {"version": 1},
        {"to": "ready", "version": "1"},
        {"to": "ready", "version": 1.5},
        {"to": "ready", "version": 1, "text": "extra"},
    ],
)
def test_a_body_that_is_not_a_status_and_a_version_is_422_without_echoing_it(
    body, judge, complete_hearing, jurisdiction_db
):
    response = judge.post(f"/api/decisions/{complete_hearing}/status", content=json.dumps(body), headers=OCTET)

    assert response.status_code == 422
    assert all("input" not in error for error in response.json()["detail"])
    assert len(versions(jurisdiction_db)) == 1


def test_a_locked_version_cannot_be_updated_through_the_orm(judge, complete_hearing, jurisdiction_db):
    issue(judge, complete_hearing)

    with Session(jurisdiction_db) as session:
        locked = session.exec(select(HearingDecisionVersion).where(HearingDecisionVersion.locked.is_(True))).one()
        locked.summary = ["Rewritten"]
        session.add(locked)
        with pytest.raises(ValueError, match="locked"):
            session.commit()
        session.rollback()
        locked = session.exec(select(HearingDecisionVersion).where(HearingDecisionVersion.locked.is_(True))).one()
        locked.locked = False  # unlocking is a change to a locked row too
        session.add(locked)
        with pytest.raises(ValueError, match="locked"):
            session.commit()
        session.rollback()
    assert _version_dump(jurisdiction_db, 2)["summary"] == ["Marked as issued. This version is locked."]
    assert _version_dump(jurisdiction_db, 2)["locked"] is True


def test_an_unlocked_version_may_still_be_changed_by_the_orm_only_locked_ones_are_guarded(
    judge, complete_hearing, jurisdiction_db
):
    with Session(jurisdiction_db) as session:
        first = session.exec(select(HearingDecisionVersion)).one()
        first.summary = ["Edited line"]
        session.add(first)
        session.commit()  # no error: the guard is for issued versions


def test_the_only_version_row_the_decision_code_updates_is_the_working_one_never_the_issued_one(
    judge, complete_hearing, jurisdiction_db
):
    """DIAAT-543: ready and back to draft after a reopen are written into the working version (the reopened one); the
    issued version is never the target of an update."""
    statements: list[tuple[str, Any]] = []

    @event.listens_for(jurisdiction_db, "before_cursor_execute")
    def _record(_conn, _cursor, statement, params, _context, _many):
        statements.append((statement, params))

    try:
        status(judge, complete_hearing, "ready", 1)
        status(judge, complete_hearing, "issued", 2)
        status(judge, complete_hearing, "draft", 3)
        status(judge, complete_hearing, "ready", 4)
        status(judge, complete_hearing, "draft", 5)
        get(judge, complete_hearing)
        get(judge, complete_hearing, "/document")
    finally:
        event.remove(jurisdiction_db, "before_cursor_execute", _record)

    writes = [(s, p) for s, p in statements if re.match(r"\s*(UPDATE|DELETE)\s", s, re.IGNORECASE)]
    assert writes, "the transitions update the decision row"
    on_versions = [(s, p) for s, p in writes if "hearing_decision_version" in s]
    assert all(s.lstrip().upper().startswith("UPDATE") for s, _ in on_versions)  # never a delete
    by_number = {v.number: v for v in versions(jurisdiction_db)}
    assert [(n, v.kind, v.locked) for n, v in by_number.items()] == [
        (1, "started", False),
        (2, "issued", True),
        (3, "reopened", False),
    ]
    assert len(on_versions) == 2  # the ready mark and the back to draft, each written into version 3
    for statement, params in on_versions:
        values = {str(value).replace("-", "") for value in (params.values() if isinstance(params, dict) else params)}
        assert by_number[3].id.hex in values, statement
        assert by_number[2].id.hex not in values, statement
    assert by_number[3].summary[-2:] == ["Marked as ready", "Back to draft"]
    assert [s for s, _ in statements if re.match(r"\s*INSERT INTO hearing_decision_version", s)]


def test_the_decision_module_never_bulk_updates_deletes_or_unlocks_a_version_row():
    source = Path(decisions.__file__).read_text()
    assert not re.search(r"(sa_update|update|delete|sa_delete)\(\s*HearingDecisionVersion", source)
    assert not re.search(r"\.locked\s*=", source)


# --- the History and the audit rows ---------------------------------------------------------------------------------------------


def test_the_decision_actions_are_in_the_hearing_history():
    for action in ("decision.ready", "decision.issue", "decision.reopen", "decision.export", "decision.restore"):
        assert action in job_history.HISTORY_ACTIONS
    assert "hearing" in job_history.HISTORY_OBJECT_TYPES


def test_a_decision_row_appears_in_the_hearings_history_for_its_owner_and_holds_no_text(
    judge, complete_hearing, template, jurisdiction_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    issue(judge, complete_hearing)
    get(judge, complete_hearing, "/document")
    status(judge, complete_hearing, "draft", 3)
    owner = store.judge_user(jurisdiction_db)

    with Session(jurisdiction_db) as session:
        items, total = job_history.hearing_history(session, complete_hearing, [], owner.id, "You", page=1, page_size=50)

    actions = [item.action for item in items]
    assert {"decision.ready", "decision.issue", "decision.export", "decision.reopen"} <= set(actions)
    assert total == len(items)
    assert all(item.actor_label == "You" for item in items if item.action.startswith("decision."))
    dumped = json.dumps([vars(item) for item in items], default=str)
    for word in ("A Smith", "1234/2026", "Costs are reserved", SAID):
        assert word not in dumped


SEEDED = "SEEDEDDICTATION about the appellant"


def test_the_audit_rows_logs_and_versions_summaries_hold_no_seeded_text(
    judge, template, jurisdiction_db, et, caplog, tmp_path, monkeypatch
):
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    hearing_id = make_hearing(
        jurisdiction_db,
        et,
        template,
        values={**VALUES, "Party1": "SEEDEDNAME Smith"},
        said=SEEDED,
        notes="<p>SEEDEDNOTES</p>",
    )

    with caplog.at_level(logging.DEBUG):
        put(judge, hearing_id)
        status(judge, hearing_id, "ready", 1)
        status(judge, hearing_id, "issued", 2)
        status(judge, hearing_id, "draft", 3)
        status(judge, hearing_id, "ready", 1)  # stale
        get(judge, hearing_id, "/document")

    audit_text = json.dumps([[r.event_type, r.object_id, r.detail] for r in _all_audit(jurisdiction_db)], default=str)
    summaries = json.dumps([v.summary for v in versions(jurisdiction_db)])
    for word in ("SEEDEDDICTATION", "SEEDEDNAME", "SEEDEDNOTES"):
        assert word not in caplog.text
        assert word not in audit_text
        assert word not in summaries


def test_the_audit_rows_carry_controlled_values_only(judge, complete_hearing, jurisdiction_db):
    issue(judge, complete_hearing)
    status(judge, complete_hearing, "draft", 3)

    for row in decision_audit(jurisdiction_db):
        assert set(row.detail) == {"from", "to", "version", "gap_count"}
        assert row.detail["from"] in {"draft", "ready", "issued"} and row.detail["to"] in {"draft", "ready", "issued"}
        assert isinstance(row.detail["version"], int) and isinstance(row.detail["gap_count"], int)


# --- a changed template follows at the next write ----------------------------------------------------------------------------------


def _hearing_on_a_new_template_version(judge, template, jurisdiction_db, as_admin, hearing_id) -> tuple[str, str]:
    """The judge pinned the hearing to another version of the template; returns (original, new) revisions."""
    original = revision_of(jurisdiction_db, template)
    changed_fields = [
        {**f, "label": "Case number (new wording)"} if f["tag"] == "Reference" else f for f in template["fields"]
    ]
    saved = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, fields=changed_fields)
    )
    assert saved.status_code == 200, saved.text
    new = revision_of(jurisdiction_db, template)
    assert new != original
    with Session(jurisdiction_db) as session:
        hearing = session.get(Hearing, hearing_id)
        hearing.template_revision = new
        session.add(hearing)
        session.commit()
    return original, new


def test_marking_ready_after_the_template_moved_moves_the_pin_and_is_409_with_the_new_document(
    judge, complete_hearing, template, jurisdiction_db, as_admin
):
    """The decision keeps its template until a write (DIAAT-539 AC 1.3.2), but a judge must not mark ready a document they
    never saw: the pin moves with a version line and the answer is 409 ``decision_changed`` with the document under the new
    template. Marking again, with the new version, is the ready (BD-decision-5-11)."""
    original, new = _hearing_on_a_new_template_version(judge, template, jurisdiction_db, as_admin, complete_hearing)

    before = get(judge, complete_hearing).json()
    refused = status(judge, complete_hearing, "ready", 1)

    assert before["template"]["revision"] == original
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "decision_changed"
    assert (detail["document"]["template"]["revision"], detail["document"]["version"]) == (new, 2)
    assert detail["document"]["state"] == "draft"
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.template_revision, row.status, row.version) == (new, "draft", 2)
    assert versions(jurisdiction_db)[-1].summary == ["Changed template"]
    assert decision_audit(jurisdiction_db) == []

    ready = status(judge, complete_hearing, "ready", 2)

    assert (ready.status_code, ready.json()["state"], ready.json()["template"]["revision"]) == (200, "ready", new)
    # the pin's version is the working one: the ready mark is written into it (DIAAT-543), no version of its own
    last = versions(jurisdiction_db)[-1]
    assert (len(versions(jurisdiction_db)), last.number) == (2, 2)
    # The template change is said once, by the comparison's own line, never also as a bare "Changed template".
    assert last.summary[0] == "Marked as ready"
    assert sum(line.startswith("Changed template") for line in last.summary) == 1
    assert any(line.startswith("Changed template: ") for line in last.summary)


def test_issuing_after_the_template_moved_is_also_409_and_a_ready_mark_does_not_survive_it(
    judge, complete_hearing, template, jurisdiction_db, as_admin
):
    status(judge, complete_hearing, "ready", 1)
    _original, new = _hearing_on_a_new_template_version(judge, template, jurisdiction_db, as_admin, complete_hearing)

    refused = status(judge, complete_hearing, "issued", 2)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    # the revision is in the hash, so the ready mark no longer holds
    assert refused.json()["detail"]["document"]["state"] == "draft"
    assert stored_row(jurisdiction_db, complete_hearing).template_revision == new
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == ["decision.ready"]


def test_back_to_draft_after_the_template_moved_follows_the_pin_in_the_same_write(
    judge, complete_hearing, template, jurisdiction_db, as_admin
):
    status(judge, complete_hearing, "ready", 1)
    _original, new = _hearing_on_a_new_template_version(judge, template, jurisdiction_db, as_admin, complete_hearing)

    response = status(judge, complete_hearing, "draft", 2)

    assert (response.status_code, response.json()["template"]["revision"]) == (200, new)
    assert versions(jurisdiction_db)[-1].summary == ["Changed template", "Back to draft"]


# --- the gates ---------------------------------------------------------------------------------------------------------------------


def test_with_the_flag_off_or_in_a_simulated_production_the_status_route_is_404_and_writes_nothing(
    judge, complete_hearing, jurisdiction_db, monkeypatch
):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    off = status(judge, complete_hearing, "ready", 1)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "true")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    production = status(judge, complete_hearing, "ready", 1)

    for refused in (off, production):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "decision_tab_off")
    assert stored_row(jurisdiction_db, complete_hearing).status == "draft"
    assert decision_audit(jurisdiction_db) == []


def test_the_status_of_another_judges_decision_is_404_and_changes_nothing(judge, complete_hearing, jurisdiction_db, et):
    from tests.unit.jurisdiction_fixtures import add_member, add_user, client_as

    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    stranger = client_as(judge.app, jurisdiction_db, other)
    stranger.headers["X-Jurisdiction"] = "ET"

    response = status(stranger, complete_hearing, "ready", 1)

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_not_found")
    assert stored_row(jurisdiction_db, complete_hearing).status == "draft"
    assert decision_audit(jurisdiction_db) == []


def test_the_status_table_is_every_stored_status_times_every_request(judge, complete_hearing, jurisdiction_db):
    """Walks the whole machine: each (stored status, effective state, request) answers as the rule says."""
    expected = []
    version = 1
    for to, outcome in (
        ("issued", 409),  # draft -> issued
        ("draft", 200),  # draft -> draft (no-op)
        ("ready", 200),  # draft -> ready
        ("ready", 200),  # ready -> ready (no-op)
        ("draft", 200),  # ready -> draft
        ("ready", 200),
        ("issued", 200),  # ready -> issued
        ("issued", 200),  # issued -> issued (no-op)
        ("ready", 409),  # issued -> ready
        ("draft", 200),  # issued -> draft: reopen
    ):
        response = status(judge, complete_hearing, to, get(judge, complete_hearing).json()["version"])
        expected.append((to, response.status_code))
        assert response.status_code == outcome, (to, response.text)
        version = get(judge, complete_hearing).json()["version"]
    assert [code for _, code in expected] == [409, 200, 200, 200, 200, 200, 200, 200, 409, 200]
    assert version == 6  # the token: ready, draft, ready, issued, reopened (the no-ops write nothing)
    # a status alone makes no version (DIAAT-543): only the issue and the reopen add one
    assert [v.kind for v in versions(jurisdiction_db)] == ["started", "issued", "reopened"]
    assert [a.event_type for a in decision_audit(jurisdiction_db)] == [
        "decision.ready",
        "decision.ready",
        "decision.issue",
        "decision.reopen",
    ]

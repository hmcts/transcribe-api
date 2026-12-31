"""DIAAT-543, DIAAT-562 (DA-12, DA-13, D40): the versions of a stored decision
(``GET /api/decisions/{hearing_id}/versions``, ``GET .../versions/{n}``, ``POST .../versions/{n}/restore``, ``POST
.../versions``; ``domain/decisions.list_versions``, ``version_document``, ``restore_version`` and ``create_version``).

Saving never makes a version by itself: every save is written into the working version (the newest, unless it is kept),
and the judge's "Create version" keeps it, so the next save starts version N+1.

On SQLite through the real application with a real uploaded template: the list is newest first and pages at 50 without
reading a snapshot; a version is read from its snapshot only (an older one shows the old text and the old answer) and read
only; a restore puts back the edits and the quotes and nothing else (the Details answers and the notes are the same bytes
after), keeps the hearing's template pin, drops what the template no longer has and says so, is refused for an issued
decision, is a new version of its own and writes one ``decision.restore`` audit row; nothing the judge wrote is in the logs,
the audit rows or the lines. The flag and production guards are the parametrised tests of ``test_decision_store.py``.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlmodel import Session, select

from tests.unit import test_decision_edit as edit_tests
from tests.unit import test_decision_status as status_tests
from tests.unit import test_decision_store as store
from tests.unit.test_decision_store import (
    OCTET,
    _all_audit,
    dictated_tag,
    get,
    is_durable,
    rows,
    set_workspace,
    stored_row,
)
from tests.unit.test_jurisdiction_templates_api import VALUES
from transcribe_api.domain import decisions, hearings
from transcribe_api.domain.models_dictation import User
from transcribe_api.domain.models_recording import Hearing, HearingDecision, HearingDecisionVersion, HearingWorkspace

pytestmark = pytest.mark.real_jurisdictions

# The fixtures of the store's, the status' and the edit tests, shared by name.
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
complete_hearing = status_tests.complete_hearing
clock = edit_tests.clock
versions = status_tests.versions
status = status_tests.status
decision_audit = status_tests.decision_audit
edit = edit_tests.edit
reset = edit_tests.reset
texts = edit_tests.texts

SEEDED = "SEEDEDRESTORE the appellant said something"


def list_versions(client, hearing_id, **query):
    return client.get(f"/api/decisions/{hearing_id}/versions", params=query)


def create(client, hearing_id):
    """ "Create version": the working version is kept, and the next save starts a new one."""
    return client.post(f"/api/decisions/{hearing_id}/versions")


def view(client, hearing_id, number):
    return client.get(f"/api/decisions/{hearing_id}/versions/{number}")


def restore(client, hearing_id, number: int, version: int | None):
    return client.post(
        f"/api/decisions/{hearing_id}/versions/{number}/restore",
        content=json.dumps({"version": version}),
        headers=OCTET,
    )


def issue_from(client, hearing_id, version: int) -> dict:
    """Ready and then issued, from the token the caller holds (``status_tests.issue`` starts from version 1)."""
    ready = status(client, hearing_id, "ready", version)
    assert ready.status_code == 200, ready.text
    issued = status(client, hearing_id, "issued", ready.json()["version"])
    assert issued.status_code == 200, issued.text
    return issued.json()


def quote(n: int, *, tag: str) -> dict:
    return {
        "id": f"q{n}",
        "recording_id": str(uuid4()),
        "day": "2026-02-12",
        "segment_id": f"seg-{n}",
        "start_time": 12.5 * n,
        "speaker": "Appellant",
        "text": f"Quoted words {n}",
        "section_tag": tag,
        "unconfirmed_words": False,
        "segment_present": True,
    }


def set_quotes(engine, hearing_id, quotes: list[dict]) -> None:
    """What decision-8 will store, written directly (the quote routes are another unit's)."""
    with Session(engine) as session:
        row = session.get(HearingDecision, stored_row(engine, hearing_id).id)
        row.quotes = quotes
        session.add(row)
        session.commit()


def workspace_of(engine, hearing_id) -> tuple[str, str]:
    with Session(engine) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        return json.dumps(workspace.form_data, sort_keys=True), json.dumps(workspace.transcript, sort_keys=True)


def edit_snapshot(engine, number: int, mutate) -> None:
    """Change what a stored version holds, as a template that has since changed would leave it."""
    with Session(engine) as session:
        row = session.exec(select(HearingDecisionVersion).where(HearingDecisionVersion.number == number)).one()
        snapshot = json.loads(json.dumps(row.snapshot))
        mutate(snapshot)
        row.snapshot = snapshot
        session.add(row)
        session.commit()


def many_versions(engine, hearing_id, total: int) -> None:
    """The decision has ``total`` versions: version 1 and then copies of it (a fast way to a long history)."""
    with Session(engine) as session:
        row = session.get(HearingDecision, stored_row(engine, hearing_id).id)
        first = session.exec(select(HearingDecisionVersion).where(HearingDecisionVersion.decision_id == row.id)).first()
        start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        for number in range(2, total + 1):
            session.add(
                HearingDecisionVersion(
                    decision_id=row.id,
                    number=number,
                    created_datetime=start + timedelta(minutes=number),
                    user_id=first.user_id,
                    kind="edit",
                    summary=[f"Line of version {number}"],
                    locked=False,
                    snapshot=first.snapshot,
                    content_hash=first.content_hash,
                )
            )
        row.version = row.revision = total
        session.add(row)
        session.commit()


@pytest.fixture
def history(judge, template, jurisdiction_db, complete_hearing, clock):
    """A decision with three versions: 1 started; 2 the judge edited the dictated box and created a version; 3 the Details
    answer changed and the written box was edited again. Returns the hearing and what the document was at 2."""
    tag = dictated_tag(template)
    second = edit(judge, complete_hearing, tag, ["Costs are for the appellant."], 1)
    assert second.status_code == 200
    at_two = get(judge, complete_hearing).json()
    kept = create(judge, complete_hearing)
    assert kept.status_code == 200, kept.text
    assert (kept.json()["version_number"], kept.json()["created"]) == (2, True)
    clock.advance(120)
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "B Jones"})
    third = edit(judge, complete_hearing, "Jurisdiction", ["ET (Employment Tribunals)"], second.json()["version"])
    assert third.status_code == 200, third.text
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2, 3]
    return complete_hearing, at_two


# --- the list -------------------------------------------------------------------------------------------------------------------


def test_the_list_is_newest_first_with_who_when_the_plain_words_and_which_is_current(
    judge, template, jurisdiction_db, history
):
    hearing_id, _at_two = history

    response = list_versions(judge, hearing_id)

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["next_before"] is None
    assert [v["number"] for v in body["versions"]] == [3, 2, 1]
    assert [v["current"] for v in body["versions"]] == [True, False, False]
    assert [v["locked"] for v in body["versions"]] == [False, False, False]
    assert {v["who"] for v in body["versions"]} == {"judge@example.test"}  # no name set: the email, as the history does
    stored_versions = versions(jurisdiction_db)
    for shown, row in zip(body["versions"], reversed(stored_versions), strict=True):
        assert shown["summary"] == row.summary
        assert datetime.fromisoformat(shown["created_at"]).replace(tzinfo=UTC) == row.created_datetime.replace(
            tzinfo=UTC
        )
    assert body["versions"][2]["summary"][0].startswith("Draft started from")
    assert any(line.startswith("Edited") for line in body["versions"][1]["summary"])
    assert set(body["versions"][0]) == {"number", "created_at", "who", "summary", "current", "locked"}


def test_who_is_the_authors_name_when_there_is_one(judge, jurisdiction_db, history):
    hearing_id, _ = history
    with Session(jurisdiction_db) as session:
        user = session.exec(select(User).where(User.email == "judge@example.test")).one()
        user.name = "Judge Judy"
        session.add(user)
        session.commit()

    assert {v["who"] for v in list_versions(judge, hearing_id).json()["versions"]} == {"Judge Judy"}


def test_an_issued_version_is_locked_in_the_list(judge, complete_hearing):
    status_tests.issue(judge, complete_hearing)

    shown = list_versions(judge, complete_hearing).json()["versions"]

    assert [(v["number"], v["locked"], v["current"]) for v in shown] == [(2, True, True), (1, False, False)]
    assert shown[0]["summary"] == ["Marked as issued. This version is locked."]


def test_the_list_pages_at_50_and_next_before_leads_to_the_older_ones(judge, jurisdiction_db, complete_hearing):
    many_versions(jurisdiction_db, complete_hearing, 120)

    first = list_versions(judge, complete_hearing).json()
    second = list_versions(judge, complete_hearing, before=first["next_before"]).json()
    third = list_versions(judge, complete_hearing, before=second["next_before"]).json()

    assert [v["number"] for v in first["versions"]] == list(range(120, 70, -1))
    assert first["next_before"] == 71
    assert [v["number"] for v in second["versions"]] == list(range(70, 20, -1))
    assert second["next_before"] == 21
    assert [v["number"] for v in third["versions"]] == list(range(20, 0, -1))
    assert third["next_before"] is None
    assert [v["current"] for v in first["versions"]].count(True) == 1 and first["versions"][0]["current"] is True
    assert not any(v["current"] for v in second["versions"] + third["versions"])
    assert len({v["number"] for v in first["versions"] + second["versions"] + third["versions"]}) == 120


def test_exactly_50_versions_is_one_page_with_no_next(judge, jurisdiction_db, complete_hearing):
    many_versions(jurisdiction_db, complete_hearing, 50)

    page = list_versions(judge, complete_hearing).json()

    assert (len(page["versions"]), page["next_before"]) == (50, None)


def test_limit_is_the_page_size_and_never_more_than_50(judge, jurisdiction_db, complete_hearing):
    many_versions(jurisdiction_db, complete_hearing, 120)

    small = list_versions(judge, complete_hearing, limit=10).json()
    huge = list_versions(judge, complete_hearing, limit=500).json()

    assert ([v["number"] for v in small["versions"]], small["next_before"]) == (list(range(120, 110, -1)), 111)
    assert (len(huge["versions"]), huge["next_before"]) == (50, 71)
    assert list_versions(judge, complete_hearing, before=1).json() == {"versions": [], "next_before": None}


@pytest.mark.parametrize("query", [{"limit": 0}, {"limit": -1}, {"before": 0}, {"before": "x"}])
def test_a_page_request_that_is_not_a_page_is_422(judge, complete_hearing, query):
    assert list_versions(judge, complete_hearing, **query).status_code == 422


def test_the_list_reads_no_snapshot_and_writes_nothing(judge, jurisdiction_db, complete_hearing):
    many_versions(jurisdiction_db, complete_hearing, 60)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(jurisdiction_db, "before_cursor_execute", record)
    try:
        before_audit = len(_all_audit(jurisdiction_db))
        statements.clear()
        assert list_versions(judge, complete_hearing).status_code == 200
    finally:
        event.remove(jurisdiction_db, "before_cursor_execute", record)

    listing = [s for s in statements if "hearing_decision_version" in s]
    assert len(listing) == 1 and "snapshot" not in listing[0]
    assert not [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert len(_all_audit(jurisdiction_db)) == before_audit
    assert rows(jurisdiction_db) == (1, 60)


def test_a_hearing_with_no_stored_decision_has_no_versions(judge, template, jurisdiction_db, et):
    hearing_id = store.make_hearing(jurisdiction_db, et, template)

    for refused in (list_versions(judge, hearing_id), view(judge, hearing_id, 1)):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "no_decision")
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, hearing_id) is False


def test_only_the_owner_reads_the_versions(judge, template, jurisdiction_db, complete_hearing, et):
    from tests.unit.jurisdiction_fixtures import add_member, add_user, client_as

    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    stranger = client_as(judge.app, jurisdiction_db, other)
    stranger.headers["X-Jurisdiction"] = "ET"

    answers = [
        list_versions(stranger, complete_hearing),
        view(stranger, complete_hearing, 1),
        restore(stranger, complete_hearing, 1, 1),
        list_versions(judge, uuid4()),
    ]

    for refused in answers:
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "hearing_not_found")
        assert "Costs" not in refused.text
    assert rows(jurisdiction_db) == (1, 1)


# --- viewing a version ---------------------------------------------------------------------------------------------------------


def test_viewing_an_older_version_shows_the_text_and_the_answer_it_had(judge, template, jurisdiction_db, history):
    hearing_id, at_two = history
    tag = dictated_tag(template)

    now = get(judge, hearing_id).json()
    viewed = view(judge, hearing_id, 2)

    assert viewed.status_code == 200, viewed.text
    assert viewed.headers["Cache-Control"] == "no-store"
    document = viewed.json()
    # the old text and the old answer (Details changed to B Jones and the written box was edited after version 2)
    assert texts(document, tag) == ["Costs are for the appellant."]
    assert texts(document, "Party1") == ["A Smith"]
    assert texts(document, "Jurisdiction") == texts(at_two, "Jurisdiction")
    assert texts(now, "Party1") == ["B Jones"] and texts(now, "Jurisdiction") == ["ET (Employment Tribunals)"]
    # everything the page draws of a document, as it was, apart from the fields of the view
    for key in ("blocks", "quotes", "gaps", "incomplete", "notice", "progress", "template", "benchnotes_filled"):
        if key == "blocks":
            assert {t: [p["text"] for p in b["paragraphs"]] for t, b in document[key].items()} == {
                t: [p["text"] for p in b["paragraphs"]] for t, b in at_two[key].items()
            }
        else:
            assert document[key] == at_two[key]
    assert document["layout"] == at_two["layout"] and document["layout"]


def test_a_view_says_which_version_it_is_is_read_only_and_carries_the_current_token(judge, template, history):
    hearing_id, _ = history

    older = view(judge, hearing_id, 2).json()
    newest = view(judge, hearing_id, 3).json()
    first = view(judge, hearing_id, 1).json()

    assert older["view"] == {"version": 2, "current": False}
    assert newest["view"] == {"version": 3, "current": True}
    assert first["view"] == {"version": 1, "current": False}
    for document in (older, newest, first):
        assert document["state"] == "draft"
        assert document["issued_at"] is None
        assert document["version"] == get(judge, hearing_id).json()["version"]  # what a restore names
        assert not any(block["editable"] for block in document["blocks"].values())
        assert document["saved_at"]
    assert "view" not in get(judge, hearing_id).json()  # only a viewed version has it


def test_viewing_a_locked_version_is_issued_with_the_time_it_was_issued(judge, jurisdiction_db, complete_hearing):
    issued = status_tests.issue(judge, complete_hearing)
    edit_back = status(judge, complete_hearing, "draft", issued["version"])  # reopen: version 3, a draft
    assert edit_back.status_code == 200

    locked = view(judge, complete_hearing, 2).json()
    draft = view(judge, complete_hearing, 3).json()
    middle = view(judge, complete_hearing, 1).json()

    assert (locked["state"], locked["view"]) == ("issued", {"version": 2, "current": False})
    assert locked["issued_at"] == locked["saved_at"] == issued["issued_at"]
    assert (draft["state"], draft["issued_at"], draft["view"]["current"]) == ("draft", None, True)
    assert middle["state"] == "draft"
    assert not any(b["editable"] for b in locked["blocks"].values())


def test_a_view_is_made_from_the_snapshot_and_ignores_the_hearings_live_data(judge, template, jurisdiction_db, history):
    hearing_id, at_two = history
    set_workspace(jurisdiction_db, hearing_id, values={**VALUES, "Party1": "C Brown"}, said="Something else entirely.")

    viewed = view(judge, hearing_id, 2).json()

    assert texts(viewed, "Party1") == ["A Smith"]
    assert texts(viewed, dictated_tag(template)) == texts(at_two, dictated_tag(template))


def test_a_view_still_reads_when_the_template_file_is_gone(judge, template, jurisdiction_db, history, monkeypatch):
    hearing_id, _ = history
    monkeypatch.setattr(decisions.setting_history, "file_of", lambda *_a, **_k: None)

    viewed = view(judge, hearing_id, 2)

    assert viewed.status_code == 200
    assert viewed.json()["layout"] == [] and viewed.json()["blocks"]


def test_a_view_is_under_the_template_the_version_was_pinned_to(
    judge, template, jurisdiction_db, complete_hearing, as_admin
):
    original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )
    assert (
        status(judge, complete_hearing, "draft", 1).status_code == 200
    )  # the pin moves: version 2, "Changed template"

    first = view(judge, complete_hearing, 1).json()
    second = view(judge, complete_hearing, 2).json()

    assert (first["template"]["revision"], second["template"]["revision"]) == (original, new)


@pytest.mark.parametrize("number", [0, -1, 4, 99, 2_147_483_648, 10**30])
def test_a_version_that_does_not_exist_is_404_and_nothing_is_written(judge, jurisdiction_db, history, number):
    hearing_id, _ = history
    before = len(_all_audit(jurisdiction_db))

    shown = view(judge, hearing_id, number)
    restored = restore(judge, hearing_id, number, 3)

    for refused in (shown, restored):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "version_not_found")
    assert rows(jurisdiction_db) == (1, 3)
    assert len(_all_audit(jurisdiction_db)) == before


def test_a_version_number_that_is_not_a_number_is_422(judge, history):
    hearing_id, _ = history

    assert view(judge, hearing_id, "x").status_code == 422
    assert restore(judge, hearing_id, "x", 3).status_code == 422


def test_viewing_writes_nothing(judge, jurisdiction_db, history):
    hearing_id, _ = history
    before = (rows(jurisdiction_db), len(_all_audit(jurisdiction_db)), stored_row(jurisdiction_db, hearing_id).revision)

    for number in (1, 2, 3):
        assert view(judge, hearing_id, number).status_code == 200

    after = (rows(jurisdiction_db), len(_all_audit(jurisdiction_db)), stored_row(jurisdiction_db, hearing_id).revision)
    assert after == before


# --- restoring a version -------------------------------------------------------------------------------------------------------


def test_a_restore_puts_back_the_versions_text_and_answers(judge, template, jurisdiction_db, history):
    """DIAAT-543 AC 5.1.3: "This makes a new version with version {n}'s text and answers." Version 2 had the dictated box
    edited and Party1 answered "A Smith"; since then Details changed (Party1 "B Jones") and the written box was edited.
    Restoring 2 gives back the dictated box's edit, takes the written box's edit away and answers Party1 in Details as it
    was; the dictation is not written."""
    hearing_id, at_two = history
    tag = dictated_tag(template)
    _form_before, transcript_before = workspace_of(jurisdiction_db, hearing_id)
    with Session(jurisdiction_db) as session:
        revision_before = session.get(HearingWorkspace, hearing_id).revision
    token = get(judge, hearing_id).json()["version"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 200, response.text
    document = response.json()
    assert response.headers["Cache-Control"] == "no-store"
    assert (document["state"], document["version"]) == ("draft", token + 1)
    assert texts(document, tag) == ["Costs are for the appellant."]
    assert document["blocks"][tag]["edited"] is True
    assert document["blocks"]["Jurisdiction"]["edited"] is False  # version 2 had no edit of it
    assert texts(document, "Party1") == texts(at_two, "Party1") == ["A Smith"]  # version 2's answer
    assert document["restored_answers"] == {"Party1": "A Smith"}
    with Session(jurisdiction_db) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        assert workspace.form_data["template"]["values"] == VALUES  # Details answers as at version 2
        assert workspace.revision == revision_before + 1  # a save of Details: a tab that read before is refused
    assert workspace_of(jurisdiction_db, hearing_id)[1] == transcript_before  # the dictation: the same bytes
    assert "view" not in document
    row = stored_row(jurisdiction_db, hearing_id)
    assert set(row.edits) == {tag}
    assert row.version == 4 and row.revision == token + 1
    reloaded = get(judge, hearing_id).json()
    assert reloaded == {k: v for k, v in document.items() if k != "restored_answers"}  # a reload shows the same


def test_the_restore_is_a_new_version_of_its_own_with_lines_that_say_which(judge, template, jurisdiction_db, history):
    hearing_id, _ = history
    blocks = get(judge, hearing_id).json()["blocks"]
    token = get(judge, hearing_id).json()["version"]

    restore(judge, hearing_id, 2, token)

    kept = versions(jurisdiction_db)
    assert [v.number for v in kept] == [1, 2, 3, 4]
    newest = kept[-1]
    assert (newest.kind, newest.locked) == ("restored", False)
    assert newest.summary[0] == "Restored version 2"
    assert f"Changed the answer to “{blocks['Party1']['label']}”" in newest.summary
    assert f"Reset “{blocks['Jurisdiction']['label']}”" in newest.summary
    assert newest.snapshot["edits"].keys() == {dictated_tag(template)}
    assert newest.snapshot["answers"]["Party1"] == "A Smith"  # a later comparison sees the answers as they are now
    assert [v.snapshot for v in kept[:3]] == [v.snapshot for v in versions(jurisdiction_db)[:3]]
    assert not hasattr(decisions, "LINE_RESTORE_SCOPE")  # restore no longer leaves the answers out
    shown = list_versions(judge, hearing_id).json()["versions"]
    assert shown[0]["number"] == 4 and shown[0]["current"] is True and shown[1]["current"] is False


def test_a_restore_gives_a_dictated_box_the_versions_words_and_leaves_the_notes(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    """The judge dictated more since version 1: restoring 1 prints what version 1 printed, as an edit of the box; what was
    dictated stays in Notes."""
    tag = dictated_tag(template)
    second = edit(judge, complete_hearing, "Jurisdiction", ["ET (Employment Tribunals)"], 1)
    assert second.status_code == 200, second.text
    at_one_words = texts(view(judge, complete_hearing, 1).json(), tag)
    clock.advance(120)
    set_workspace(jurisdiction_db, complete_hearing, said="Something said later.")
    _form, transcript_before = workspace_of(jurisdiction_db, complete_hearing)
    now = get(judge, complete_hearing).json()
    assert texts(now, tag) != at_one_words

    response = restore(judge, complete_hearing, 1, now["version"])

    assert response.status_code == 200, response.text
    assert texts(response.json(), tag) == at_one_words
    assert response.json()["blocks"][tag]["edited"] is True
    assert response.json()["blocks"][tag]["source_changed"] is False  # made from the dictation as it is now
    assert workspace_of(jurisdiction_db, complete_hearing)[1] == transcript_before


def test_a_restored_box_is_measured_against_the_dictation_now_not_the_edit_it_replaces(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    """Copilot review: the box's edit before the restore was made from older dictation; the words the restore puts back
    are not that edit, so they take no "dictation changed" warning from it: none until the dictation changes again."""
    tag = dictated_tag(template)
    second = edit(judge, complete_hearing, tag, ["Mine."], 1)
    assert second.status_code == 200, second.text
    clock.advance(120)
    set_workspace(jurisdiction_db, complete_hearing, said="Something said later.")
    now = get(judge, complete_hearing).json()
    assert now["blocks"][tag]["source_changed"] is True  # the edit was made before that was said

    response = restore(judge, complete_hearing, 1, now["version"])

    assert response.status_code == 200, response.text
    assert texts(response.json(), tag) == texts(view(judge, complete_hearing, 1).json(), tag)
    assert response.json()["blocks"][tag]["source_changed"] is False


def test_a_question_the_version_did_not_have_keeps_its_answer(judge, jurisdiction_db, history):
    """An answer to a question the template asks since the version was made is left as Details has it."""
    hearing_id, _ = history
    edit_snapshot(jurisdiction_db, 2, lambda snapshot: snapshot["document"]["blocks"].pop("Party1"))
    token = get(judge, hearing_id).json()["version"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 200, response.text
    assert texts(response.json(), "Party1") == ["B Jones"]
    assert "Party1" not in response.json()["restored_answers"]


def test_a_tab_that_read_details_before_the_restore_is_refused(judge, jurisdiction_db, history):
    """The restore is a save of Details: a save naming the revision read before it is refused (and the page then puts
    only its own changes on top), so the restored answers are never silently written over."""
    hearing_id, _ = history
    with Session(jurisdiction_db) as session:
        held = session.get(HearingWorkspace, hearing_id).revision
    token = get(judge, hearing_id).json()["version"]
    assert restore(judge, hearing_id, 2, token).status_code == 200

    with Session(jurisdiction_db) as session:
        record = hearings.find_hearing(session, hearing_id)
        workspace = session.get(HearingWorkspace, hearing_id)
        saved = hearings.save_workspace(
            session, record, workspace.updated_by, record.jurisdiction_id, workspace.transcript, {}, base_revision=held
        )
    assert saved.status == "conflict"


def test_put_answers_writes_over_no_save_it_had_not_read(judge, jurisdiction_db, history):
    """Review (DIAAT-543): a session that read the workspace earlier must not write that old copy back over a save made
    since. The workspace is read again under its lock, and the revision goes on from the one stored."""
    hearing_id, _ = history
    with Session(jurisdiction_db) as session:
        stale = session.get(HearingWorkspace, hearing_id)  # read before the other save
        assert stale is not None
        with Session(jurisdiction_db) as other:
            saved = other.get(HearingWorkspace, hearing_id)
            form = json.loads(json.dumps(saved.form_data))
            form["notes"] = "<p>Written in the other tab.</p>"
            saved.form_data, saved.revision = form, saved.revision + 1
            other.add(saved)
            other.commit()
            stored_revision = saved.revision
        record = hearings.find_hearing(session, hearing_id)
        revision = hearings.put_answers(
            session, record, stale.updated_by, record.jurisdiction_id, {"Party1": "C Brown"}
        )
        session.commit()
    assert revision == stored_revision + 1
    with Session(jurisdiction_db) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        assert workspace.form_data["notes"] == "<p>Written in the other tab.</p>"
        assert workspace.form_data["template"]["values"]["Party1"] == "C Brown"
        assert workspace.revision == stored_revision + 1


def test_a_restore_on_a_hearing_whose_workspace_was_cleared_gives_it_one_with_the_answers(
    judge, jurisdiction_db, history
):
    hearing_id, _ = history
    with Session(jurisdiction_db) as session:
        assert hearings.delete_workspace(session, hearing_id)
    token = get(judge, hearing_id).json()["version"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 200, response.text
    assert response.json()["restored_answers"]["Party1"] == "A Smith"
    with Session(jurisdiction_db) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        hearing_revision = session.get(Hearing, hearing_id).workspace_revision
        assert workspace.form_data["template"]["values"] == VALUES
        assert workspace.revision == hearing_revision  # the first save after a clear goes on from the cleared one
    assert texts(response.json(), "Party1") == ["A Smith"]


def test_an_answer_the_question_no_longer_takes_is_not_restored_and_the_line_says_so(judge, jurisdiction_db, history):
    hearing_id, _ = history
    edit_snapshot(jurisdiction_db, 2, lambda snapshot: snapshot["answers"].update({"Party1Title": "Not an option"}))
    set_workspace(jurisdiction_db, hearing_id, values={**VALUES, "Party1": "B Jones", "Party1Title": "Respondent"})
    token = get(judge, hearing_id).json()["version"]
    label = get(judge, hearing_id).json()["blocks"]["Party1Title"]["label"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 200, response.text
    assert "Party1Title" not in response.json()["restored_answers"]
    assert texts(response.json(), "Party1Title") == ["Respondent"]
    assert f"Not restored: the answer to “{label}” is no longer one it takes" in versions(jurisdiction_db)[-1].summary


def test_a_box_the_version_had_nothing_in_prints_nothing_after_the_restore(judge, template, jurisdiction_db, history):
    """Copilot review: a version made before anything was dictated gives its empty box back (as an edit; the notes stay)."""
    hearing_id, _ = history
    tag = dictated_tag(template)

    def nothing_dictated_then(snapshot):
        block = snapshot["document"]["blocks"][tag]
        block["state"] = "empty_dictated"
        block["paragraphs"] = [{"text": "[Judgment text: nothing dictated yet]"}]
        snapshot["edits"].pop(tag, None)

    edit_snapshot(jurisdiction_db, 2, nothing_dictated_then)
    _form, transcript_before = workspace_of(jurisdiction_db, hearing_id)
    token = get(judge, hearing_id).json()["version"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 200, response.text
    block = response.json()["blocks"][tag]
    assert [p["text"] for p in block["paragraphs"] if not p["text"].startswith("[")] == []
    assert block["edited"] is True
    assert block["source_changed"] is False  # made from the dictation as it is now: no warning until it changes
    assert workspace_of(jurisdiction_db, hearing_id)[1] == transcript_before


def test_a_box_the_version_had_empty_under_a_quote_stays_a_gap_with_its_quote(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    """Copilot review: the quote under an empty box comes back as a quote, never as the box's words, so the box is still
    empty and the decision still incomplete (it can't be marked ready by a restore)."""
    tag = dictated_tag(template)
    first = quote(1, tag=tag)
    set_quotes(jurisdiction_db, complete_hearing, [first])
    two = edit(judge, complete_hearing, "Jurisdiction", ["ET (Employment Tribunals)"], 1)
    assert two.status_code == 200, two.text

    def nothing_dictated_then(snapshot):
        block = snapshot["document"]["blocks"][tag]
        block["state"] = "empty_dictated"
        block["paragraphs"] = [
            {"text": "[Judgment text: nothing dictated yet]"},
            {"text": "Appellant said: “Quoted words 1”"},
        ]

    edit_snapshot(jurisdiction_db, 2, nothing_dictated_then)
    clock.advance(120)

    response = restore(judge, complete_hearing, 2, two.json()["version"])

    assert response.status_code == 200, response.text
    document = response.json()
    assert document["blocks"][tag]["state"] == "empty_dictated"
    assert any(gap["tag"] == tag for gap in document["gaps"])
    assert [q["id"] for q in document["quotes"]] == ["q1"]
    stored_edit = stored_row(jurisdiction_db, complete_hearing).edits[tag]
    assert stored_edit["paragraphs"] == [] and "quotes_inline" not in stored_edit
    assert document["blocks"][tag]["source_changed"] is False


def test_a_quote_under_a_box_stays_a_quote_when_the_box_gets_the_versions_words(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    """Copilot review: the version's words for a box that now has a quote under it (one moved there from a box the
    template lost, say) don't hold that quote: the quote is still printed under the box, not lost in the edit."""
    tag = dictated_tag(template)
    set_quotes(jurisdiction_db, complete_hearing, [quote(1, tag=tag)])
    two = edit(judge, complete_hearing, tag, ["Words of version two."], 1)
    assert two.status_code == 200, two.text
    assert create(judge, complete_hearing).json()["created"] is True  # version 2 kept: the next save is version 3

    def without_the_quote(snapshot):
        snapshot["document"]["blocks"][tag]["paragraphs"] = [{"text": "Words of version two."}]
        snapshot["edits"].pop(tag, None)

    edit_snapshot(jurisdiction_db, 2, without_the_quote)
    clock.advance(120)
    three = edit(judge, complete_hearing, tag, ["Words since."], two.json()["version"])
    assert three.status_code == 200, three.text
    clock.advance(120)

    response = restore(judge, complete_hearing, 2, three.json()["version"])

    assert response.status_code == 200, response.text
    printed = texts(response.json(), tag)
    assert printed[0] == "Words of version two."
    assert any("Quoted words 1" in text for text in printed)
    assert [q["id"] for q in response.json()["quotes"]] == ["q1"]
    assert "quotes_inline" not in stored_row(jurisdiction_db, complete_hearing).edits[tag]


def test_with_the_versions_template_unreadable_a_box_of_dictation_and_an_orphan_quote_is_not_made_an_edit(
    judge, template, jurisdiction_db, complete_hearing, clock, monkeypatch
):
    """Copilot review: a box the version printed as its dictation followed by a quote whose box its template lacked (the
    fallback box unknown: the template unreadable, and more than one box ending so) is not given those words as an edit:
    it follows dictation again."""
    monkeypatch.setattr(decisions, "_fallback_box_of", lambda *_args: None)
    # Today's template places that quote under no box (its box another one this template has, say).
    monkeypatch.setattr(decisions.decision_preview, "quote_target", lambda _fields: None)
    tag = dictated_tag(template)
    orphan = quote(1, tag="Gone")
    printed = decisions.decision_preview.quote_text(decisions.Quote.model_validate(orphan))
    dictated = texts(get(judge, complete_hearing).json(), tag)

    def dictation_and_an_orphan_quote(snapshot):
        snapshot["template"]["id"] = str(uuid4())  # the version's template cannot be read
        snapshot["quotes"] = [orphan]
        snapshot["document"]["blocks"][tag]["paragraphs"] = [{"text": t} for t in [*dictated, printed]]
        snapshot["edits"].pop(tag, None)

    edit_snapshot(jurisdiction_db, 1, dictation_and_an_orphan_quote)
    clock.advance(120)
    two = edit(judge, complete_hearing, tag, ["Words since."], 1)
    assert two.status_code == 200, two.text
    clock.advance(120)

    response = restore(judge, complete_hearing, 1, two.json()["version"])

    assert response.status_code == 200, response.text
    assert tag not in (stored_row(jurisdiction_db, complete_hearing).edits or {})
    assert [q["id"] for q in response.json()["quotes"]] == ["q1"]
    set_workspace(jurisdiction_db, complete_hearing, said="Dictated after the restore.")
    assert any("Dictated after the restore." in t for t in texts(get(judge, complete_hearing).json(), tag))


def test_a_box_whose_quote_prints_elsewhere_since_a_template_change_is_not_made_an_edit(
    judge, template, jurisdiction_db, complete_hearing, clock, monkeypatch
):
    """Copilot review: the version printed a quote under this box (its template's fallback box); today's template
    places it elsewhere. The box's own words are its dictation as it prints now: it is not made an edit (which would
    stop dictation coming into it), and the quote stays a quote."""
    tag = dictated_tag(template)
    monkeypatch.setattr(decisions, "_fallback_box_of", lambda *_args: tag)
    # Today's template places that quote under no box (another box this template has, say).
    monkeypatch.setattr(decisions.decision_preview, "quote_target", lambda _fields: None)
    orphan = quote(1, tag="Gone")
    printed = decisions.decision_preview.quote_text(decisions.Quote.model_validate(orphan))
    dictated = texts(get(judge, complete_hearing).json(), tag)

    def dictation_and_a_quote_under_it(snapshot):
        snapshot["quotes"] = [orphan]
        snapshot["document"]["blocks"][tag]["paragraphs"] = [{"text": t} for t in [*dictated, printed]]
        snapshot["edits"].pop(tag, None)

    edit_snapshot(jurisdiction_db, 1, dictation_and_a_quote_under_it)
    clock.advance(120)
    two = edit(judge, complete_hearing, tag, ["Words since."], 1)
    assert two.status_code == 200, two.text
    clock.advance(120)

    response = restore(judge, complete_hearing, 1, two.json()["version"])

    assert response.status_code == 200, response.text
    assert tag not in (stored_row(jurisdiction_db, complete_hearing).edits or {})
    assert [q["id"] for q in response.json()["quotes"]] == ["q1"]
    set_workspace(jurisdiction_db, complete_hearing, said="Dictated after the restore.")
    assert any("Dictated after the restore." in t for t in texts(get(judge, complete_hearing).json(), tag))


def test_with_the_versions_fallback_box_unknown_a_box_of_the_judges_words_keeps_them_all(
    judge, template, jurisdiction_db, complete_hearing, clock, monkeypatch
):
    """The counterpart: a box with words of the judge's before that quote keeps every paragraph, the quote's words too
    (which of them were the quote cannot be told, so nothing of the judge's is taken off)."""
    monkeypatch.setattr(decisions, "_fallback_box_of", lambda *_args: None)
    monkeypatch.setattr(decisions.decision_preview, "quote_target", lambda _fields: None)
    tag = dictated_tag(template)
    orphan = quote(1, tag="Gone")
    printed = decisions.decision_preview.quote_text(decisions.Quote.model_validate(orphan))

    def the_judges_words_and_an_orphan_quote(snapshot):
        snapshot["template"]["id"] = str(uuid4())
        snapshot["quotes"] = [orphan]
        snapshot["document"]["blocks"][tag]["paragraphs"] = [{"text": "Mine."}, {"text": printed}]
        snapshot["edits"].pop(tag, None)

    edit_snapshot(jurisdiction_db, 1, the_judges_words_and_an_orphan_quote)
    clock.advance(120)
    two = edit(judge, complete_hearing, tag, ["Words since."], 1)
    assert two.status_code == 200, two.text
    clock.advance(120)

    response = restore(judge, complete_hearing, 1, two.json()["version"])

    assert response.status_code == 200, response.text
    stored = stored_row(jurisdiction_db, complete_hearing).edits[tag]
    assert [p["text"] for p in stored["paragraphs"]] == ["Mine.", printed]


def test_a_box_whose_edit_comes_back_from_the_version_keeps_its_reworded_quote(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    """Copilot review: the version's own edit of a box (a quote reworded in it, ``quotes_inline``) comes back as it was;
    it is not made again, so the quote is not printed a second time under the reworded words."""
    tag = dictated_tag(template)
    set_quotes(jurisdiction_db, complete_hearing, [quote(1, tag=tag)])
    current = get(judge, complete_hearing).json()
    words = [p["text"] for p in current["blocks"][tag]["paragraphs"]]
    reworded = [*words[:-1], "The appellant agreed (reworded)."]
    two = edit(judge, complete_hearing, tag, reworded, current["version"])
    assert two.status_code == 200, two.text
    assert create(judge, complete_hearing).json()["created"] is True  # version 2 kept: the next save is version 3
    assert stored_row(jurisdiction_db, complete_hearing).edits[tag].get("quotes_inline") == ["q1"]
    # A second quote that the version also holds, placed under this box (moved here from a box the template lost).
    edit_snapshot(jurisdiction_db, 2, lambda snapshot: snapshot["quotes"].append(quote(2, tag=tag)))
    clock.advance(120)
    three = edit(judge, complete_hearing, tag, ["Something else."], two.json()["version"])
    assert three.status_code == 200, three.text
    clock.advance(120)

    response = restore(judge, complete_hearing, 2, three.json()["version"])

    assert response.status_code == 200, response.text
    printed = texts(response.json(), tag)
    assert printed[: len(reworded)] == reworded
    assert sum("Quoted words 1" in text for text in printed) == 0  # reworded, not printed again
    assert sum("Quoted words 2" in text for text in printed) == 1  # the moved one, under the box
    assert stored_row(jurisdiction_db, complete_hearing).edits[tag].get("quotes_inline") == ["q1"]


def test_a_box_the_version_could_edit_that_the_template_no_longer_has_is_named(judge, jurisdiction_db, history):
    """Copilot review: a box with no edit of its own is not dropped without a line either."""
    hearing_id, _ = history

    def a_box_that_has_gone(snapshot):
        snapshot["document"]["blocks"]["GoneBox"] = {
            "label": "Gone heading",
            "kind": "written",
            "state": "filled",
            "editable": True,
            "paragraphs": [{"text": "words of a box that has gone"}],
        }

    edit_snapshot(jurisdiction_db, 2, a_box_that_has_gone)
    token = get(judge, hearing_id).json()["version"]

    assert restore(judge, hearing_id, 2, token).status_code == 200
    lines = versions(jurisdiction_db)[-1].summary
    assert lines.count("Not restored: “Gone heading” is not in this template") == 1


def test_a_ready_decision_whose_answers_but_not_words_come_back_stays_ready_in_the_list(
    judge, jurisdiction_db, history
):
    """Copilot review: the restore saved Details, so a decision still ready records that revision (DIAAT-542 list)."""
    hearing_id, _ = history
    assert (
        create(judge, hearing_id).json()["created"] is True
    )  # version 3 kept, so the ready mark is not written into it
    # Version 3's answers, but with a trailing space the document does not print.
    edit_snapshot(jurisdiction_db, 3, lambda snapshot: snapshot["answers"].update({"Party1": "B Jones "}))
    ready = status(judge, hearing_id, "ready", get(judge, hearing_id).json()["version"])
    assert ready.status_code == 200, ready.text

    response = restore(judge, hearing_id, 3, ready.json()["version"])

    assert response.status_code == 200, response.text
    assert response.json()["restored_answers"] == {"Party1": "B Jones "}
    assert response.json()["state"] == "ready"
    with Session(jurisdiction_db) as session:
        revision = session.get(HearingWorkspace, hearing_id).revision
        assert stored_row(jurisdiction_db, hearing_id).ready_workspace_revision == revision
        assert decisions.decision_summaries(session, [hearing_id])[hearing_id].state == "ready"


def test_put_answers_refuses_when_a_workspace_appeared_since_the_caller_looked(judge, jurisdiction_db, history):
    """Copilot review: a first Details save made after the restore found no workspace is never answered over."""
    hearing_id, _ = history
    with Session(jurisdiction_db) as session:
        record = hearings.find_hearing(session, hearing_id)
        with pytest.raises(hearings.WorkspaceRaced):
            hearings.put_answers(
                session, record, record.user_id, record.jurisdiction_id, {"Party1": "C Brown"}, had_workspace=False
            )
        session.rollback()
    with Session(jurisdiction_db) as session:
        assert session.get(HearingWorkspace, hearing_id).form_data["template"]["values"]["Party1"] == "B Jones"


def test_put_answers_refuses_a_workspace_that_appeared_before_locking_it(judge, jurisdiction_db, history, monkeypatch):
    """Copilot review: the restore holds the hearing row by then, and a clear of the new workspace holds that workspace
    while it waits for the hearing row: the workspace is refused before its row is locked, so the two never deadlock."""
    hearing_id, _ = history

    def never(*_args, **_kwargs):
        raise AssertionError("the workspace that appeared was locked")

    monkeypatch.setattr(hearings, "lock_workspace", never)
    with Session(jurisdiction_db) as session:
        record = hearings.find_hearing(session, hearing_id)
        with pytest.raises(hearings.WorkspaceRaced):
            hearings.put_answers(
                session, record, record.user_id, record.jurisdiction_id, {"Party1": "C Brown"}, had_workspace=False
            )
        session.rollback()


def test_a_first_details_save_made_during_a_restore_of_a_hearing_with_none_is_409(
    judge, template, jurisdiction_db, history, monkeypatch
):
    """Copilot review: with no answers to put back and no workspace when the restore looked, a first save made meanwhile
    would be recorded as the restored answers: the restore is refused instead."""
    hearing_id, _ = history
    with Session(jurisdiction_db) as session:
        assert hearings.delete_workspace(session, hearing_id)
    edit_snapshot(jurisdiction_db, 2, lambda snapshot: snapshot.update({"answers": {}}))
    real = hearings.workspace_exists
    monkeypatch.setattr(hearings, "workspace_exists", lambda session, h: True if h == hearing_id else real(session, h))
    token = get(judge, hearing_id).json()["version"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "decision_changed"
    assert len(versions(jurisdiction_db)) == 3


def test_a_question_the_template_no_longer_asks_is_named_in_a_line(judge, jurisdiction_db, history):
    hearing_id, _ = history

    def a_question_that_has_gone(snapshot):
        snapshot["document"]["blocks"]["OldQuestion"] = {"label": "Old question", "kind": "question", "state": "filled"}
        snapshot["answers"]["OldQuestion"] = "an old answer"

    edit_snapshot(jurisdiction_db, 2, a_question_that_has_gone)
    token = get(judge, hearing_id).json()["version"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 200, response.text
    assert "OldQuestion" not in response.json()["restored_answers"]
    assert "Not restored: “Old question” is not in this template" in versions(jurisdiction_db)[-1].summary


def test_a_ready_decision_restored_to_the_same_words_records_the_workspace_it_checked(judge, jurisdiction_db, history):
    """Copilot review: a text-only restore that leaves the decision ready records the Details revision it checked, so
    the list does not say drafting for a workspace saved before the restore."""
    hearing_id, _ = history
    ready = status(judge, hearing_id, "ready", get(judge, hearing_id).json()["version"])
    assert ready.status_code == 200, ready.text
    with Session(jurisdiction_db) as session:  # a Details save that changed nothing, after the ready mark
        workspace = session.get(HearingWorkspace, hearing_id)
        workspace.revision += 1
        session.add(workspace)
        session.commit()
        assert decisions.decision_summaries(session, [hearing_id])[hearing_id].state == "draft"

    response = restore(judge, hearing_id, 3, ready.json()["version"])

    assert response.status_code == 200, response.text
    assert response.json()["state"] == "ready" and response.json()["restored_answers"] == {}
    with Session(jurisdiction_db) as session:
        assert decisions.decision_summaries(session, [hearing_id])[hearing_id].state == "ready"


def test_restoring_the_current_answers_writes_nothing_to_details(judge, jurisdiction_db, history):
    hearing_id, _ = history
    token = get(judge, hearing_id).json()["version"]
    with Session(jurisdiction_db) as session:
        held = session.get(HearingWorkspace, hearing_id).revision

    response = restore(judge, hearing_id, 3, token)

    assert response.status_code == 200, response.text
    assert response.json()["restored_answers"] == {}
    with Session(jurisdiction_db) as session:
        assert session.get(HearingWorkspace, hearing_id).revision == held


def test_a_restore_writes_one_audit_row_with_the_two_version_numbers_only(judge, jurisdiction_db, history):
    hearing_id, _ = history
    before = len(decision_audit(jurisdiction_db))
    token = get(judge, hearing_id).json()["version"]

    restore(judge, hearing_id, 1, token)

    rows_ = [r for r in decision_audit(jurisdiction_db) if r.event_type == "decision.restore"]
    assert len(rows_) == 1 and len(decision_audit(jurisdiction_db)) == before + 1
    (audit,) = rows_
    assert (audit.object_type, audit.object_id) == ("hearing", str(hearing_id))
    assert audit.detail == {"from_version": 1, "to_version": 4}


def test_restoring_version_1_takes_every_edit_away(judge, template, jurisdiction_db, history):
    hearing_id, _ = history
    token = get(judge, hearing_id).json()["version"]

    document = restore(judge, hearing_id, 1, token).json()

    assert stored_row(jurisdiction_db, hearing_id).edits == {}
    assert not any(block["edited"] for block in document["blocks"].values())
    assert texts(document, dictated_tag(template)) == ["The claim succeeds.", "Costs are reserved."]


def test_the_quotes_are_put_back_too_and_the_lines_say_so(judge, template, jurisdiction_db, complete_hearing, clock):
    tag = dictated_tag(template)
    first, second = quote(1, tag=tag), quote(2, tag=tag)
    set_quotes(jurisdiction_db, complete_hearing, [first])
    two = edit(judge, complete_hearing, tag, ["Mine."], 1)  # version 2 holds quote 1
    assert two.status_code == 200
    create(judge, complete_hearing)
    clock.advance(120)
    set_quotes(jurisdiction_db, complete_hearing, [first, second])
    three = edit(judge, complete_hearing, tag, ["Mine, changed."], two.json()["version"])
    assert [q["id"] for q in three.json()["quotes"]] == ["q1", "q2"]
    clock.advance(120)

    response = restore(judge, complete_hearing, 2, three.json()["version"])

    assert response.status_code == 200, response.text
    assert [q["id"] for q in response.json()["quotes"]] == ["q1"]
    assert [q["id"] for q in stored_row(jurisdiction_db, complete_hearing).quotes] == ["q1"]
    newest = versions(jurisdiction_db)[-1]
    assert "Put back 1 quote" in newest.summary
    assert [q["id"] for q in newest.snapshot["quotes"]] == ["q1"]

    # and back to a version with none: all are removed
    clock.advance(120)
    gone = restore(judge, complete_hearing, 1, response.json()["version"])
    assert gone.json()["quotes"] == []
    assert versions(jurisdiction_db)[-1].summary[:2] == [
        "Restored version 1",
        "Reset “" + response.json()["blocks"][tag]["label"] + "”",
    ]
    assert "Removed all quotes" in versions(jurisdiction_db)[-1].summary


def test_an_edit_whose_box_is_not_in_the_template_is_dropped_and_the_line_says_which(
    judge, template, jurisdiction_db, history
):
    hearing_id, _ = history
    tag = dictated_tag(template)

    def leave_a_box_the_template_no_longer_has(snapshot):
        snapshot["edits"]["OldBox"] = {
            "paragraphs": [{"text": "words of a box that has gone"}],
            "edited_at": "2026-12-18T10:00:00+00:00",
            "base_hash": "0" * 64,
        }
        snapshot["document"]["blocks"]["OldBox"] = {"label": "Old heading", "kind": "written"}
        snapshot["edits"]["Party1"] = {"paragraphs": [{"text": "a question is not edited"}], "base_hash": "0" * 64}

    edit_snapshot(jurisdiction_db, 2, leave_a_box_the_template_no_longer_has)
    token = get(judge, hearing_id).json()["version"]
    party_label = get(judge, hearing_id).json()["blocks"]["Party1"]["label"]

    response = restore(judge, hearing_id, 2, token)

    assert response.status_code == 200, response.text
    assert set(stored_row(jurisdiction_db, hearing_id).edits) == {tag}
    lines = versions(jurisdiction_db)[-1].summary
    assert "Not restored: “Old heading” is not in this template" in lines
    assert f"Not restored: “{party_label}” cannot be edited in this template" in lines
    assert lines[0] == "Restored version 2"
    assert "words of a box that has gone" not in json.dumps(response.json())


def test_an_edit_whose_box_has_no_label_in_the_snapshot_is_named_by_its_tag(judge, template, jurisdiction_db, history):
    hearing_id, _ = history
    edit_snapshot(
        jurisdiction_db,
        2,
        lambda s: s["edits"].update({"Vanished": {"paragraphs": [{"text": "x"}], "base_hash": "0" * 64}}),
    )

    restore(judge, hearing_id, 2, get(judge, hearing_id).json()["version"])

    assert "Not restored: “Vanished” is not in this template" in versions(jurisdiction_db)[-1].summary


def test_an_issued_decision_cannot_be_restored_and_nothing_is_written(
    judge, template, jurisdiction_db, complete_hearing
):
    edit(judge, complete_hearing, dictated_tag(template), ["Mine."], 1)
    issued = issue_from(judge, complete_hearing, 2)  # ready (3), issued (4)
    before = [(v.number, v.summary, v.snapshot) for v in versions(jurisdiction_db)]
    before_audit = len(_all_audit(jurisdiction_db))

    for number in (1, 2, issued["version"]):
        for token in (issued["version"], 1, None):
            refused = restore(judge, complete_hearing, number, token)
            assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_issued")
            assert "Mine" not in refused.text

    assert [(v.number, v.summary, v.snapshot) for v in versions(jurisdiction_db)] == before
    assert len(_all_audit(jurisdiction_db)) == before_audit
    assert stored_row(jurisdiction_db, complete_hearing).status == "issued"


def test_after_a_new_version_of_an_issued_decision_a_restore_works_and_the_issued_one_is_kept(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)
    issued = issue_from(judge, complete_hearing, 2)
    reopened = status(judge, complete_hearing, "draft", issued["version"]).json()
    clock.advance(120)
    edited = edit(judge, complete_hearing, tag, ["Changed after reopening."], reopened["version"])  # into version 4
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [
        (1, "started"),
        (2, "edit"),
        (3, "issued"),
        (4, "reopened"),
    ]
    locked_before = status_tests._version_dump(jurisdiction_db, 3)

    response = restore(judge, complete_hearing, 3, edited.json()["version"])

    assert response.status_code == 200, response.text
    assert texts(response.json(), tag) == ["Mine."]
    assert response.json()["state"] == "draft"
    assert status_tests._version_dump(jurisdiction_db, 3) == locked_before
    assert [(v.number, v.kind, v.locked) for v in versions(jurisdiction_db)][2:] == [
        (3, "issued", True),
        (4, "reopened", False),
        (5, "restored", False),
    ]


def test_a_stale_token_is_409_with_the_current_document_and_nothing_is_written(
    judge, template, jurisdiction_db, history
):
    hearing_id, _ = history
    current = get(judge, hearing_id).json()
    before = [(v.number, v.summary) for v in versions(jurisdiction_db)]

    refused = restore(judge, hearing_id, 2, current["version"] - 1)
    missing = restore(judge, hearing_id, 2, None)

    for answer in (refused, missing):
        assert (answer.status_code, answer.json()["detail"]["code"]) == (409, "decision_changed")
        assert answer.json()["detail"]["document"] == current
    assert [(v.number, v.summary) for v in versions(jurisdiction_db)] == before
    assert stored_row(jurisdiction_db, hearing_id).edits.keys() == {"Jurisdiction", dictated_tag(template)}


def test_a_token_read_before_another_tabs_save_is_refused(judge, template, jurisdiction_db, history, clock):
    hearing_id, _ = history
    token = get(judge, hearing_id).json()["version"]
    clock.advance(10)
    assert edit(judge, hearing_id, "Jurisdiction", ["Another tab."], token).status_code == 200  # joins version 3

    refused = restore(judge, hearing_id, 1, token)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    assert stored_row(jurisdiction_db, hearing_id).edits["Jurisdiction"]["paragraphs"][0]["text"] == "Another tab."


def test_a_restore_that_loses_the_compare_and_set_is_409_and_writes_nothing(
    judge, template, jurisdiction_db, history, monkeypatch
):
    hearing_id, _ = history
    token = get(judge, hearing_id).json()["version"]
    real = decisions.decision_row

    def another_tab_got_in_first(session, hearing, **kwargs):
        row = real(session, hearing, **kwargs)
        if kwargs.get("lock") and row is not None:
            with Session(jurisdiction_db) as other:
                bumped = other.get(HearingDecision, row.id)
                bumped.revision = row.revision + 1
                other.add(bumped)
                other.commit()
            monkeypatch.setattr(decisions, "decision_row", real)
        return row

    monkeypatch.setattr(decisions, "decision_row", another_tab_got_in_first)

    refused = restore(judge, hearing_id, 1, token)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    assert len(versions(jurisdiction_db)) == 3
    assert not [r for r in decision_audit(jurisdiction_db) if r.event_type == "decision.restore"]


def test_a_restore_adds_a_version_of_its_own_keeps_the_working_one_before_it_and_the_next_edit_joins_it(
    judge, template, jurisdiction_db, history, clock
):
    hearing_id, _ = history
    tag = dictated_tag(template)
    token = get(judge, hearing_id).json()["version"]
    before = status_tests._version_dump(jurisdiction_db, 3)  # the working version
    clock.advance(5)

    restored = restore(judge, hearing_id, 2, token)
    clock.advance(5)
    again = edit(judge, hearing_id, tag, ["After the restore."], restored.json()["version"])

    assert again.status_code == 200
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [
        (1, "started"),
        (2, "saved"),
        (3, "edit"),
        (4, "restored"),
    ]
    assert status_tests._version_dump(jurisdiction_db, 3) == before  # what was there before the restore is kept
    newest = versions(jurisdiction_db)[-1]
    assert newest.summary[0] == "Restored version 2"
    assert [p["text"] for p in newest.snapshot["edits"][tag]["paragraphs"]] == ["After the restore."]


def test_a_restore_of_the_current_version_is_still_a_new_version(judge, template, jurisdiction_db, history):
    hearing_id, _ = history
    token = get(judge, hearing_id).json()["version"]

    response = restore(judge, hearing_id, 3, token)

    assert response.status_code == 200
    assert versions(jurisdiction_db)[-1].summary[0] == "Restored version 3"
    assert response.json()["version"] == token + 1


def test_a_ready_decision_goes_back_to_draft_when_the_restore_changes_it_and_stays_ready_when_it_does_not(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    two = edit(judge, complete_hearing, tag, ["Mine."], 1).json()  # version 2: edited
    ready = status(judge, complete_hearing, "ready", two["version"]).json()
    assert ready["state"] == "ready"

    same = restore(judge, complete_hearing, 2, ready["version"]).json()  # the same edits and quotes: nothing changes
    assert same["state"] == "ready"
    assert stored_row(jurisdiction_db, complete_hearing).status == "ready"

    changed = restore(judge, complete_hearing, 1, same["version"]).json()  # takes the edit away
    assert changed["state"] == "draft"
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.ready_hash) == ("draft", None)


def test_the_gap_count_follows_the_restored_content(judge, template, jurisdiction_db, complete_hearing, clock):
    tag = dictated_tag(template)
    first = edit(judge, complete_hearing, tag, [], 1)  # an empty dictated box is a gap again
    assert first.json()["gaps"] and stored_row(jurisdiction_db, complete_hearing).gap_count == 1
    clock.advance(120)

    document = restore(judge, complete_hearing, 1, first.json()["version"]).json()

    assert document["gaps"] == []
    assert stored_row(jurisdiction_db, complete_hearing).gap_count == 0


def test_a_restore_after_the_hearings_template_moved_moves_the_pin_first_and_keeps_the_new_one(
    judge, template, jurisdiction_db, complete_hearing, as_admin
):
    tag = dictated_tag(template)
    edit(judge, complete_hearing, tag, ["Mine."], 1)
    create(judge, complete_hearing)  # version 2 kept: the pin's move is version 3
    original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )

    refused = restore(judge, complete_hearing, 2, 2)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "decision_changed")
    document = refused.json()["detail"]["document"]
    assert document["template"]["revision"] == new
    assert versions(jurisdiction_db)[-1].summary[0].startswith("Changed template")

    kept = restore(judge, complete_hearing, 2, document["version"])

    assert kept.status_code == 200, kept.text
    assert kept.json()["template"]["revision"] == new  # not moved back to the template version 2 was made under
    assert stored_row(jurisdiction_db, complete_hearing).template_revision == new
    assert view(judge, complete_hearing, 2).json()["template"]["revision"] == original  # the old one is still as it was


def test_a_restore_without_a_usable_template_is_404_and_writes_nothing(
    judge, template, jurisdiction_db, history, monkeypatch
):
    hearing_id, _ = history
    token = get(judge, hearing_id).json()["version"]

    def gone(*_args, **_kwargs):
        raise decisions.Refused(404, decisions.TEMPLATE_NOT_AVAILABLE, "gone")

    monkeypatch.setattr(decisions, "_template_of", gone)

    refused = restore(judge, hearing_id, 2, token)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "template_not_available")
    assert len(versions(jurisdiction_db)) == 3
    # a version can still be read: it needs no template
    assert view(judge, hearing_id, 2).status_code == 200


def test_the_restore_body_takes_only_the_version(judge, jurisdiction_db, history):
    hearing_id, _ = history
    token = get(judge, hearing_id).json()["version"]

    extra = judge.post(
        f"/api/decisions/{hearing_id}/versions/2/restore",
        content=json.dumps({"version": token, "paragraphs": ["x"]}),
        headers=OCTET,
    )
    wrong_type = judge.post(
        f"/api/decisions/{hearing_id}/versions/2/restore",
        content=json.dumps({"version": token}),
        headers={"Content-Type": "text/plain"},
    )

    assert extra.status_code == 422
    assert wrong_type.status_code == 415  # the body is read as every decision write is
    assert len(versions(jurisdiction_db)) == 3


def test_nothing_the_judge_wrote_is_in_the_logs_the_audit_rows_or_the_lines_of_a_restore(
    judge, template, jurisdiction_db, complete_hearing, clock, caplog
):
    tag = dictated_tag(template)
    set_quotes(jurisdiction_db, complete_hearing, [quote(1, tag=tag)])
    two = edit(judge, complete_hearing, tag, [SEEDED], 1).json()
    clock.advance(120)
    three = edit(judge, complete_hearing, "Jurisdiction", ["SEEDEDWRITTEN"], two["version"]).json()
    clock.advance(120)

    with caplog.at_level(logging.DEBUG):
        view(judge, complete_hearing, 2)
        list_versions(judge, complete_hearing)
        restored = restore(judge, complete_hearing, 1, three["version"])
        restore(judge, complete_hearing, 2, 1)  # stale

    assert restored.status_code == 200
    audit = json.dumps([[r.event_type, r.object_id, r.detail] for r in _all_audit(jurisdiction_db)], default=str)
    lines = json.dumps([v.summary for v in versions(jurisdiction_db)])
    listing = json.dumps(list_versions(judge, complete_hearing).json())
    for word in ("SEEDEDRESTORE", "SEEDEDWRITTEN", "Quoted words"):
        assert word not in caplog.text
        assert word not in audit
        assert word not in lines
        assert word not in listing


# --- the working version and "Create version" (DIAAT-543: saving never makes a version; the judge makes one) --------------


def _kept_columns(engine, number: int) -> tuple:
    dumped = status_tests._version_dump(engine, number)
    return dumped["kind"], dumped["summary"], dumped["snapshot"], dumped["content_hash"], dumped["locked"]


def test_saves_join_the_working_version_and_its_lines_describe_them(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    token = 1
    for words in (["First."], ["First, then more."], ["First, then more and more."]):
        clock.advance(600)
        saved = edit(judge, complete_hearing, tag, words, token)
        assert saved.status_code == 200, saved.text
        token = saved.json()["version"]
    clock.advance(600)
    other_box = edit(judge, complete_hearing, "Jurisdiction", ["ET (Employment Tribunals)"], token)
    assert other_box.status_code == 200, other_box.text

    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "edit")]
    labels = {t: other_box.json()["blocks"][t]["label"] for t in (tag, "Jurisdiction")}
    working = versions(jurisdiction_db)[-1]
    assert working.summary == [f"Edited “{labels['Jurisdiction']}”", f"Edited “{labels[tag]}”"]
    assert [p["text"] for p in working.snapshot["edits"][tag]["paragraphs"]] == ["First, then more and more."]
    assert working.created_datetime.replace(tzinfo=UTC) == clock.now  # the time of the last save written into it
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.version, row.revision) == (2, 5)  # four saves, four tokens, one version
    listed = list_versions(judge, complete_hearing).json()["versions"]
    assert [(v["number"], v["current"]) for v in listed] == [(2, True), (1, False)]


def test_create_version_keeps_the_working_version_and_the_next_edit_makes_the_next_one(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    edited = edit(judge, complete_hearing, tag, ["Mine."], 1)
    working = _kept_columns(jurisdiction_db, 2)
    clock.advance(60)

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert made.headers["Cache-Control"] == "no-store"
    body = made.json()
    assert (body["version_number"], body["created"]) == (2, True)
    assert body["version"] == edited.json()["version"]  # the decision row is not written: the token holds
    assert texts(body, tag) == ["Mine."]
    assert _kept_columns(jurisdiction_db, 2) == ("saved", *working[1:])  # kept as it was, now the judge's
    assert versions(jurisdiction_db)[-1].created_datetime.replace(tzinfo=UTC) == clock.now
    kept = _kept_columns(jurisdiction_db, 2)

    again = create(judge, complete_hearing)

    assert again.status_code == 200, again.text
    assert (again.json()["version_number"], again.json()["created"]) == (2, False)  # nothing changed since
    assert [v.number for v in versions(jurisdiction_db)] == [1, 2]

    clock.advance(1)
    after = edit(judge, complete_hearing, tag, ["Mine, and more."], body["version"])

    assert after.status_code == 200, after.text
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "saved"), (3, "edit")]
    assert _kept_columns(jurisdiction_db, 2) == kept  # never written into again
    assert stored_row(jurisdiction_db, complete_hearing).version == 3
    third = create(judge, complete_hearing).json()
    assert (third["version_number"], third["created"]) == (3, True)


def test_create_version_takes_a_details_change_into_the_working_version_it_keeps(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    # Details are saved to the hearing, not to the decision: the version kept is the document as it now is.
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    stale = _kept_columns(jurisdiction_db, 2)
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "B Jones"})
    shown = get(judge, complete_hearing).json()

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert (made.json()["version_number"], made.json()["created"]) == (2, True)
    kept = versions(jurisdiction_db)[-1]
    assert (kept.number, kept.kind) == (2, "saved")
    assert kept.content_hash != stale[3]  # the answer changed the document since that save
    assert kept.snapshot["document"]["blocks"] == shown["blocks"]
    assert any(line.startswith("Changed the answer to") for line in kept.summary)
    assert any(line.startswith(("Edited", "Dictated")) for line in kept.summary)


def test_create_version_after_a_kept_one_adds_a_version_when_details_have_changed_since(
    judge, template, jurisdiction_db, complete_hearing, clock
):
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    assert create(judge, complete_hearing).json()["created"] is True
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "B Jones"})
    shown = get(judge, complete_hearing).json()

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert (made.json()["version_number"], made.json()["created"]) == (3, True)
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "saved"), (3, "saved")]
    third = versions(jurisdiction_db)[-1]
    assert third.snapshot["document"]["blocks"] == shown["blocks"]
    assert any(line.startswith("Changed the answer to") for line in third.summary)
    assert stored_row(jurisdiction_db, complete_hearing).version == 3


def test_create_version_after_the_hearings_template_moved_moves_the_pin_first_and_keeps_nothing(
    judge, template, jurisdiction_db, complete_hearing, as_admin
):
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    _original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )

    made = create(judge, complete_hearing)

    assert made.status_code == 409, made.text
    detail = made.json()["detail"]
    assert detail["code"] == "decision_changed"
    assert detail["document"]["template"]["revision"] == new  # the judge reads it under the new one first
    assert "saved" not in [v.kind for v in versions(jurisdiction_db)]


def test_create_version_read_with_the_hearings_old_template_never_moves_the_decision_back_to_it(
    judge, template, jurisdiction_db, complete_hearing, as_admin, monkeypatch
):
    """Copilot review: the route reads the hearing before the locks are taken, so it may hold the template the hearing had
    before another request moved it and the decision's pin. The pin is read again under the locks: the decision is not
    moved back to the old template, and the version is kept under the new one."""
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )
    moved = create(judge, complete_hearing)  # moves the decision's pin to the new template (409, to read it first)
    assert moved.status_code == 409, moved.text
    assert stored_row(jurisdiction_db, complete_hearing).template_revision == new
    real = decisions.create_version

    def with_the_hearing_as_read_before(session, record, user, jurisdiction):
        return real(session, dataclasses.replace(record, template_revision=original), user, jurisdiction)

    monkeypatch.setattr(decisions, "create_version", with_the_hearing_as_read_before)

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert made.json()["template"]["revision"] == new
    assert stored_row(jurisdiction_db, complete_hearing).template_revision == new
    assert versions(jurisdiction_db)[-1].kind == "saved"


def test_a_first_details_save_that_lands_while_create_version_starts_the_decision_is_409_and_nothing_is_kept(
    judge, template, jurisdiction_db, et, monkeypatch
):
    """Copilot review: with no decision and no workspace, a first Details save can commit after the first check for one.
    The check is made again once the decision is inserted and the hearing row held: version 1 is not kept with the
    answers as they were before that save; the answer is 409 and nothing is written."""
    hearing_id = store.make_hearing(jurisdiction_db, et, template, workspace=False)
    checks = iter([False, True])  # none at the first check; the first Details save has landed by the second
    monkeypatch.setattr(hearings, "workspace_exists", lambda *_args: next(checks))

    made = create(judge, hearing_id)

    assert made.status_code == 409, made.text
    assert made.json()["detail"]["code"] == "decision_changed"
    assert rows(jurisdiction_db) == (0, 0)


def test_a_first_create_version_answers_with_the_decision_as_it_held_it_not_a_save_made_after(
    judge, template, jurisdiction_db, et
):
    """Copilot review: the answer is made before the commit lets the rows go, so a save another tab makes right after it
    is not read into it: the page never gets that save's token with this text, and cannot overwrite it."""
    from sqlalchemy import update as sa_update
    from sqlmodel import Session as ModelSession

    hearing_id = store.make_hearing(jurisdiction_db, et, template)
    saved_since = []

    def another_tab_saves(session):
        if saved_since or stored_row_or_none(jurisdiction_db, hearing_id) is None:
            return
        saved_since.append(True)
        with Session(jurisdiction_db) as other:
            other.execute(
                sa_update(HearingDecision)
                .where(HearingDecision.hearing_id == hearing_id)
                .values(revision=HearingDecision.revision + 1)
            )
            other.commit()

    event.listen(ModelSession, "after_commit", another_tab_saves)
    try:
        made = create(judge, hearing_id)
    finally:
        event.remove(ModelSession, "after_commit", another_tab_saves)

    assert made.status_code == 200, made.text
    assert (made.json()["version_number"], made.json()["created"]) == (1, True)
    assert made.json()["version"] == 1  # the decision as this request held it
    assert (
        stored_row(jurisdiction_db, hearing_id).revision == 2
    )  # the other tab's save, which a save on 1 is refused by


def stored_row_or_none(engine, hearing_id):
    with Session(engine) as session:
        return session.exec(select(HearingDecision).where(HearingDecision.hearing_id == hearing_id)).first()


def test_create_version_holds_the_hearing_only_once_a_decision_is_there(
    judge, template, jurisdiction_db, et, monkeypatch
):
    """Copilot review: with no decision yet, the hearing's pin is read but not held: the decision is inserted first and the
    hearing row taken after it, as every first decision write takes them, so a first edit made meanwhile never deadlocks
    with this one. With a decision, it is held (after the decision row)."""
    calls: list[bool] = []
    real = hearings.lock_template_pin

    def recording(session, record, *, lock=True):
        calls.append(lock)
        return real(session, record, lock=lock)

    monkeypatch.setattr(hearings, "lock_template_pin", recording)
    hearing_id = store.make_hearing(jurisdiction_db, et, template)

    assert create(judge, hearing_id).json()["created"] is True  # starts the decision
    assert edit(judge, hearing_id, dictated_tag(template), ["Mine."], 1).status_code == 200
    assert create(judge, hearing_id).json()["created"] is True

    # Starting it: read unheld, then held once the decision is inserted; with a decision: held after its row.
    assert calls == [False, True, True]


def test_a_restore_read_with_the_hearings_old_template_follows_the_one_it_has_now(
    judge, template, jurisdiction_db, complete_hearing, as_admin, monkeypatch
):
    """Copilot review: the route reads the hearing before the locks; the pin is read again, held, under them. A hearing
    moved to another template since is followed (409, the document under it to read first), never restored under the old
    one with its answers checked against that."""
    tag = dictated_tag(template)
    two = edit(judge, complete_hearing, tag, ["Mine."], 1)
    assert two.status_code == 200, two.text
    original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )
    real = decisions.restore_version

    def with_the_hearing_as_read_before(session, record, *args, **kwargs):
        return real(session, dataclasses.replace(record, template_revision=original), *args, **kwargs)

    monkeypatch.setattr(decisions, "restore_version", with_the_hearing_as_read_before)

    response = restore(judge, complete_hearing, 1, two.json()["version"])

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "decision_changed"
    assert detail["document"]["template"]["revision"] == new
    assert stored_row(jurisdiction_db, complete_hearing).template_revision == new


def test_create_version_keeps_a_version_when_only_what_was_dictated_under_an_edited_box_changed(
    judge, template, jurisdiction_db, complete_hearing
):
    # The box prints the judge's edit, so the printed text (and its hash) stays the same: the dictation under it moved.
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    assert create(judge, complete_hearing).json()["created"] is True
    set_workspace(jurisdiction_db, complete_hearing, said="Something else was said after all.")

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert (made.json()["version_number"], made.json()["created"]) == (3, True)
    assert versions(jurisdiction_db)[-1].kind == "saved"


def test_create_version_is_activity_in_the_hearing(judge, template, jurisdiction_db, complete_hearing, clock):
    """Copilot review: keeping a version is a write in the hearing, so it moves its last activity, as every write does."""
    assert edit(judge, complete_hearing, dictated_tag(template), ["Mine."], 1).status_code == 200
    clock.advance(120)
    with Session(jurisdiction_db) as session:  # last active a day before this test's clock
        hearing = session.get(Hearing, complete_hearing)
        hearing.last_activity_at = clock() - timedelta(days=1)
        session.add(hearing)
        session.commit()

    assert create(judge, complete_hearing).json()["created"] is True

    with Session(jurisdiction_db) as session:
        hearing = session.get(Hearing, complete_hearing)
        assert hearing.last_activity_at is not None
        assert hearing.last_activity_at.replace(tzinfo=None) == clock().replace(tzinfo=None)


def test_create_version_of_a_ready_decision_that_has_changed_since_puts_it_back_to_draft(
    judge, jurisdiction_db, complete_hearing
):
    """Copilot review: as on every other write, a ready decision whose document is no longer the one marked ready (Details
    changed since) is a draft again when a version of it is kept, so the list and the decision agree."""
    ready = status(judge, complete_hearing, "ready", 1)
    assert ready.status_code == 200, ready.text
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": "B Jones"})

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert made.json()["state"] == "draft"
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.ready_hash) == ("draft", None)


def test_create_version_of_a_ready_decision_that_has_not_changed_keeps_it_ready(
    judge, jurisdiction_db, complete_hearing
):
    ready = status(judge, complete_hearing, "ready", 1)
    assert ready.status_code == 200, ready.text

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert stored_row(jurisdiction_db, complete_hearing).status == "ready"


def test_create_version_puts_the_decisions_gap_count_right(judge, template, jurisdiction_db, complete_hearing):
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    before = stored_row(jurisdiction_db, complete_hearing).gap_count
    set_workspace(jurisdiction_db, complete_hearing, values={**VALUES, "Party1": ""})

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    gaps = len(made.json()["gaps"])
    assert gaps != before  # Details cleared a required answer since the last save
    assert stored_row(jurisdiction_db, complete_hearing).gap_count == gaps


def test_the_quotes_a_version_printed_under_a_box_are_its_own_placement_not_todays():
    def q(n: int, tag: str) -> dict:
        return {
            "id": f"q{n}",
            "recording_id": "r",
            "segment_id": f"s{n}",
            "start_time": 1.0,
            "speaker": "Witness",
            "text": f"Words {n}.",
            "section_tag": tag,
        }

    snapshot = {"quotes": [q(1, "Evidence"), q(2, "Reasons"), q(3, "Gone")]}
    blocks = {"Evidence": {"kind": "dictated"}, "Reasons": {"kind": "dictated"}, "Title": {"kind": "question"}}

    # Under the fallback box (Evidence): its own, and the one whose box the version's template did not have.
    assert decisions._quotes_printed_under(snapshot, blocks, "Evidence", "Evidence") == [
        "Witness said: “Words 1.”",
        "Witness said: “Words 3.”",
    ]
    # Under Reasons: only its own; the orphan printed under the fallback box, not here.
    assert decisions._quotes_printed_under(snapshot, blocks, "Reasons", "Evidence") == ["Witness said: “Words 2.”"]
    # The version's template cannot be read: the orphan is taken off nowhere.
    assert decisions._quotes_printed_under(snapshot, blocks, "Evidence", None) == ["Witness said: “Words 1.”"]


def test_with_the_versions_template_unreadable_its_fallback_box_is_the_one_its_quotes_end(monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise decisions.Refused(404, decisions.TEMPLATE_NOT_AVAILABLE, "gone")

    monkeypatch.setattr(decisions, "_template_of", unavailable)

    def q(n: int, tag: str) -> dict:
        return {
            "id": f"q{n}",
            "recording_id": "r",
            "segment_id": f"s{n}",
            "start_time": 1.0,
            "speaker": "Witness",
            "text": f"Words {n}.",
            "section_tag": tag,
        }

    def box(*texts: str) -> dict:
        return {"kind": "dictated", "paragraphs": [{"text": t} for t in texts]}

    snapshot = {"template": {"id": str(uuid4()), "revision": "r"}, "quotes": [q(1, "Evidence"), q(2, "Gone")]}
    blocks = {
        "Evidence": box("Own words.", "Witness said: “Words 1.”", "Witness said: “Words 2.”"),
        # Its own last paragraph happens to read as the orphan quote: it is not where the quote printed.
        "Reasons": box("Witness said: “Words 2.”"),
    }

    assert decisions._fallback_box_of(None, None, None, snapshot, blocks) == "Evidence"
    # Two boxes, neither the Evidence one, that both end so: which one cannot be told, so none.
    snapshot["quotes"] = [q(2, "Gone")]
    blocks = {
        "Background": box("Own.", "Witness said: “Words 2.”"),
        "Reasons": box("Mine.", "Witness said: “Words 2.”"),
    }
    assert decisions._fallback_box_of(None, None, None, snapshot, blocks) is None


def test_create_version_goes_on_with_the_decision_another_request_started_meanwhile(
    judge, template, jurisdiction_db, et, monkeypatch
):
    hearing_id = store.make_hearing(jurisdiction_db, et, template)
    original = decisions._started

    def another_request_starts_it_first(built, record, user, jurisdiction, now):
        with Session(jurisdiction_db) as other:
            theirs, first = original(built, record, user, jurisdiction, now)
            other.add(theirs)
            other.flush()
            other.add(first)
            other.commit()
        return original(built, record, user, jurisdiction, now)

    monkeypatch.setattr(decisions, "_started", another_request_starts_it_first)
    made = create(judge, hearing_id)

    # The one started meanwhile is the decision: nothing changed since its version 1, which is kept already.
    assert made.status_code == 200, made.text
    assert (made.json()["version_number"], made.json()["created"]) == (1, False)
    assert rows(jurisdiction_db) == (1, 1)


def test_create_version_starts_nothing_when_a_first_workspace_save_lands_while_it_builds(
    judge, template, jurisdiction_db, et, monkeypatch
):
    hearing_id = store.make_hearing(jurisdiction_db, et, template)
    with Session(jurisdiction_db) as session:
        held = session.get(HearingWorkspace, hearing_id)
        copied = {c.name: getattr(held, c.name) for c in HearingWorkspace.__table__.columns}
        session.delete(held)
        session.commit()
    original = decisions._build

    def build_while_a_first_save_lands(*args, **kwargs):
        with Session(jurisdiction_db) as other:
            if other.get(HearingWorkspace, hearing_id) is None:
                other.add(HearingWorkspace(**copied))
                other.commit()
        return original(*args, **kwargs)

    monkeypatch.setattr(decisions, "_build", build_while_a_first_save_lands)
    made = create(judge, hearing_id)

    assert made.status_code == 409, made.text
    assert rows(jurisdiction_db) == (0, 0)  # no decision started from what it read before the save


def test_create_version_keeps_nothing_when_the_document_cannot_be_built(
    judge, template, jurisdiction_db, complete_hearing, monkeypatch
):
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    before = _kept_columns(jurisdiction_db, 2)

    def unavailable(*_args, **_kwargs):
        raise decisions.Refused(404, decisions.TEMPLATE_NOT_AVAILABLE, "The template is not available.")

    monkeypatch.setattr(decisions, "_build", unavailable)
    made = create(judge, complete_hearing)

    assert made.status_code == 404, made.text
    assert _kept_columns(jurisdiction_db, 2) == before  # still the working version: a later save goes into it
    assert before[0] == "edit"


def test_a_working_version_after_a_kept_one_keeps_each_events_own_line_and_says_the_reset_once(
    judge, template, jurisdiction_db, complete_hearing
):
    tag = dictated_tag(template)
    edited = edit(judge, complete_hearing, tag, ["Mine."], 1)
    label = edited.json()["blocks"][tag]["label"]
    assert create(judge, complete_hearing).json()["created"] is True
    reset_answer = reset(judge, complete_hearing, tag)
    assert reset_answer.status_code == 200, reset_answer.text

    later = edit(judge, complete_hearing, "Jurisdiction", ["ET (Employment Tribunals)"], reset_answer.json()["version"])

    assert later.status_code == 200, later.text
    other = later.json()["blocks"]["Jurisdiction"]["label"]
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)][-1] == (3, "reset")
    assert versions(jurisdiction_db)[-1].summary == [f"Reset “{label}” to the filled-in text", f"Edited “{other}”"]


def test_a_box_dictated_twice_in_the_working_version_says_its_last_count_once(
    judge, template, jurisdiction_db, complete_hearing
):
    tag = dictated_tag(template)
    token = edit(judge, complete_hearing, "Jurisdiction", ["ET (Employment Tribunals)"], 1).json()["version"]
    for said in ("one two three", "one two three four"):
        set_workspace(jurisdiction_db, complete_hearing, said=said)
        saved = edit(judge, complete_hearing, "Jurisdiction", [f"ET {said}"], token)
        assert saved.status_code == 200, saved.text
        token = saved.json()["version"]

    dictated = [line for line in versions(jurisdiction_db)[-1].summary if line.startswith("Dictated")]
    label = get(judge, complete_hearing).json()["blocks"][tag]["label"]
    assert dictated == [f"Dictated “{label}” (4 words)"]


def test_the_same_hash_under_another_template_is_not_the_same_content():
    version = HearingDecisionVersion(
        decision_id=uuid4(),
        number=2,
        user_id=uuid4(),
        kind="saved",
        summary=[],
        snapshot={"template": {"id": "a", "revision": "1"}},
        content_hash="h",
    )

    assert decisions._same_content(version, {"template": {"id": "a"}}, "h") is True
    assert decisions._same_content(version, {"template": {"id": "b"}}, "h") is False  # a move between two alike
    assert decisions._same_content(version, {"template": {"id": "a"}}, "other") is False
    assert decisions._same_content(None, {"template": {"id": "a"}}, "h") is False


def test_what_a_snapshot_holds_leaves_out_only_when_and_by_which_save_it_was_read():
    one = {"document": {"blocks": {"A": 1}, "version": 1, "saved_at": "x", "state": "draft"}, "dictation": {"A": 3}}
    two = {"document": {"blocks": {"A": 1}, "version": 2, "saved_at": "y", "state": "ready"}, "dictation": {"A": 3}}
    moved = {**two, "dictation": {"A": 4}}

    assert decisions._what_it_holds(one) == decisions._what_it_holds(two)
    assert decisions._what_it_holds(one) != decisions._what_it_holds(moved)  # what was dictated under a box changed


def test_create_version_keeps_nothing_when_a_first_workspace_save_lands_while_it_builds(
    judge, template, jurisdiction_db, complete_hearing, monkeypatch
):
    tag = dictated_tag(template)
    assert edit(judge, complete_hearing, tag, ["Mine."], 1).status_code == 200
    with Session(jurisdiction_db) as session:
        held = session.get(HearingWorkspace, complete_hearing)
        copied = {c.name: getattr(held, c.name) for c in HearingWorkspace.__table__.columns}
        session.delete(held)
        session.commit()
    before = _kept_columns(jurisdiction_db, 2)
    original = decisions._build

    def build_while_a_first_save_lands(*args, **kwargs):
        with Session(jurisdiction_db) as other:
            if other.get(HearingWorkspace, complete_hearing) is None:
                other.add(HearingWorkspace(**copied))
                other.commit()
        return original(*args, **kwargs)

    monkeypatch.setattr(decisions, "_build", build_while_a_first_save_lands)
    made = create(judge, complete_hearing)

    assert made.status_code == 409, made.text
    assert made.json()["detail"]["code"] == "decision_changed"
    assert _kept_columns(jurisdiction_db, 2) == before  # still the working version


def test_create_version_with_nothing_changed_since_the_decision_started_writes_nothing(
    judge, jurisdiction_db, complete_hearing
):
    before = [_kept_columns(jurisdiction_db, 1)]
    revision = stored_row(jurisdiction_db, complete_hearing).revision

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    assert (made.json()["version_number"], made.json()["created"]) == (1, False)
    assert [_kept_columns(jurisdiction_db, 1)] == before
    assert stored_row(jurisdiction_db, complete_hearing).revision == revision
    assert rows(jurisdiction_db) == (1, 1)


def test_create_version_with_no_stored_decision_starts_it_as_version_1(judge, template, jurisdiction_db, et):
    hearing_id = store.make_hearing(jurisdiction_db, et, template)
    assert rows(jurisdiction_db) == (0, 0)

    made = create(judge, hearing_id)

    assert made.status_code == 200, made.text
    body = made.json()
    assert (body["version_number"], body["created"], body["state"]) == (1, True, "draft")
    assert rows(jurisdiction_db) == (1, 1)
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started")]
    assert is_durable(jurisdiction_db, hearing_id) is True
    again = create(judge, hearing_id).json()
    assert (again["version_number"], again["created"]) == (1, False)
    assert rows(jurisdiction_db) == (1, 1)


def test_create_version_on_an_issued_decision_writes_nothing(judge, jurisdiction_db, complete_hearing):
    issued = status_tests.issue(judge, complete_hearing)
    before = [_kept_columns(jurisdiction_db, n) for n in (1, 2)]

    made = create(judge, complete_hearing)

    assert made.status_code == 200, made.text
    body = made.json()
    assert (body["version_number"], body["created"], body["state"]) == (2, False, "issued")
    assert body["version"] == issued["version"]
    assert [_kept_columns(jurisdiction_db, n) for n in (1, 2)] == before
    assert len(versions(jurisdiction_db)) == 2


def test_only_the_owner_creates_a_version(judge, template, jurisdiction_db, complete_hearing, et):
    from tests.unit.jurisdiction_fixtures import add_member, add_user, client_as

    edit(judge, complete_hearing, dictated_tag(template), ["Costs are for the appellant."], 1)
    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    stranger = client_as(judge.app, jurisdiction_db, other)
    stranger.headers["X-Jurisdiction"] = "ET"
    fresh = store.make_hearing(jurisdiction_db, et, template)

    answers = [create(stranger, complete_hearing), create(stranger, fresh), create(judge, uuid4())]

    for refused in answers:
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "hearing_not_found")
        assert "Costs" not in refused.text
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "edit")]
    assert rows(jurisdiction_db) == (1, 2)
    assert is_durable(jurisdiction_db, fresh) is False


def test_marking_ready_and_back_to_draft_with_no_working_version_and_no_change_write_no_version_row(
    judge, template, jurisdiction_db, complete_hearing
):
    edited = edit(judge, complete_hearing, dictated_tag(template), ["Mine."], 1)
    create(judge, complete_hearing)
    before = [_kept_columns(jurisdiction_db, n) for n in (1, 2)]

    ready = status(judge, complete_hearing, "ready", edited.json()["version"])
    back = status(judge, complete_hearing, "draft", ready.json()["version"])

    assert (ready.status_code, ready.json()["state"], back.status_code, back.json()["state"]) == (
        200,
        "ready",
        200,
        "draft",
    )
    assert [_kept_columns(jurisdiction_db, n) for n in (1, 2)] == before
    assert rows(jurisdiction_db) == (1, 2)
    assert stored_row(jurisdiction_db, complete_hearing).version == 2
    assert back.json()["version"] == edited.json()["version"] + 2  # the token still moves at each write


def test_marking_ready_and_back_to_draft_with_a_working_version_join_its_lines(
    judge, template, jurisdiction_db, complete_hearing
):
    tag = dictated_tag(template)
    edited = edit(judge, complete_hearing, tag, ["Mine."], 1)
    label = edited.json()["blocks"][tag]["label"]

    ready = status(judge, complete_hearing, "ready", edited.json()["version"])

    assert ready.status_code == 200, ready.text
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "edit")]
    working = versions(jurisdiction_db)[-1]
    assert working.summary == ["Marked as ready", f"Edited “{label}”"]
    assert working.content_hash == stored_row(jurisdiction_db, complete_hearing).ready_hash

    back = status(judge, complete_hearing, "draft", ready.json()["version"])

    assert back.status_code == 200, back.text
    assert len(versions(jurisdiction_db)) == 2
    assert versions(jurisdiction_db)[-1].summary == ["Marked as ready", "Back to draft", f"Edited “{label}”"]


# --- the pure helpers ----------------------------------------------------------------------------------------------------------


def test_a_box_left_quiet_does_not_hide_another_box_with_the_same_label(monkeypatch):
    """Copilot review: the "Edited" line an event left out is kept out by the box's tag, not its label: a written box and
    a dictated box may share a label, and an edit of the other one is still said."""
    from types import SimpleNamespace

    def snapshot(**edits: str) -> dict:
        return {
            "document": {
                "blocks": {
                    "Written": {"label": "Reasons", "kind": "written"},
                    "Dictated": {"label": "Reasons", "kind": "dictated"},
                }
            },
            "edits": {tag: {"paragraphs": [{"text": words}]} for tag, words in edits.items()},
        }

    base = snapshot()
    monkeypatch.setattr(decisions, "_version_row", lambda *_args: SimpleNamespace(snapshot=base))
    row = SimpleNamespace(id=uuid4())
    # The judge edits the written box: its save says so.
    first = snapshot(Written="The judge's words.")
    working = SimpleNamespace(number=2, snapshot=copy.deepcopy(base), summary=[])
    lines = decisions._joined_lines(None, row, working, ["Edited “Reasons”"], first)
    assert lines == ["Edited “Reasons”"]

    # Then a quote taken out of the dictated box (the same label) changes its edit; the event's own line says what
    # happened, and that box's "Edited" is left out. The written box's edit is still said.
    second = snapshot(Written="The judge's words.", Dictated="Words without the quote.")
    working = SimpleNamespace(number=2, snapshot=first, summary=lines)
    lines = decisions._joined_lines(None, row, working, ["Removed a quote"], second)

    assert lines == ["Removed a quote", "Edited “Reasons”"]
    assert second[decisions.QUIET_EDITS] == ["Dictated"]


def test_a_box_reset_to_the_filled_in_text_does_not_hide_another_boxs_reset_with_the_same_label(monkeypatch):
    """Copilot review: after "Reset “L” to the filled-in text" the comparison's plain "Reset “L”" for that box is not said
    again, by the box's tag: another box with the same label whose edit is taken away later is still said."""
    from types import SimpleNamespace

    def snapshot(**edits: str) -> dict:
        return {
            "document": {
                "blocks": {
                    "Written": {"label": "Reasons", "kind": "written"},
                    "Dictated": {"label": "Reasons", "kind": "dictated"},
                }
            },
            "edits": {tag: {"paragraphs": [{"text": words}]} for tag, words in edits.items()},
        }

    base = snapshot(Written="Mine.", Dictated="Also mine.")
    monkeypatch.setattr(decisions, "_version_row", lambda *_args: SimpleNamespace(snapshot=base))
    row = SimpleNamespace(id=uuid4())
    # The written box is reset to the filled-in text (as ``reset_edit`` writes it).
    first = {**snapshot(Dictated="Also mine."), decisions.RESET_TO_SOURCE: ["Written"]}
    working = SimpleNamespace(number=2, snapshot=copy.deepcopy(base), summary=[])
    lines = decisions._joined_lines(None, row, working, ["Reset “Reasons” to the filled-in text"], first)
    assert lines == ["Reset “Reasons” to the filled-in text"]

    # Then the dictated box's edit goes too, by a save that does not say so (a restore's comparison, say).
    second = snapshot()
    working = SimpleNamespace(number=2, snapshot=first, summary=lines)
    lines = decisions._joined_lines(None, row, working, [], second)

    assert lines == ["Reset “Reasons” to the filled-in text", "Reset “Reasons”"]
    assert second[decisions.RESET_TO_SOURCE] == ["Written"]


def test_without_trailing_takes_off_only_the_quotes_printed_at_the_end():
    """Copilot review: a paragraph of the box's own that reads as a quote does stays (and so does its count)."""
    quoted = "Appellant said: “Yes.”"
    assert decisions._without_trailing(["Mine.", quoted], [quoted]) == ["Mine."]
    assert decisions._without_trailing([quoted, "Mine.", quoted], [quoted]) == [quoted, "Mine."]
    assert decisions._without_trailing(["Mine."], [quoted]) == ["Mine."]
    assert decisions._without_trailing(["A", "q1", "q2"], ["q1", "q2"]) == ["A"]


def test_quote_line_is_made_only_when_the_quoted_passages_change():
    assert decisions._quote_line([{"id": "a"}], [{"id": "a"}]) == []
    assert decisions._quote_line([], []) == []
    assert decisions._quote_line([], [{"id": "a"}]) == ["Put back 1 quote"]
    assert decisions._quote_line([{"id": "a"}], [{"id": "a"}, {"id": "b"}]) == ["Put back 2 quotes"]
    assert decisions._quote_line([{"id": "a"}], []) == ["Removed all quotes"]
    assert decisions._quote_line(["not a quote"], [{"id": "a"}]) == ["Put back 1 quote"]

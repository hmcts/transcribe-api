"""DIAAT-562, DIAAT-539 (D33, D38, D4, DA-5, DA-6, DA-7, DA-13): a hearing's stored decision
(``domain/decisions.py``, ``domain/decision_inputs.py``, ``GET`` and ``PUT /api/decisions/{hearing_id}`` and ``GET
/{hearing_id}/document``).

On SQLite through the real application, with a real uploaded template (the fixtures of the preview's tests): a read
writes nothing and a stored row is made only by ``PUT``; the document is built from the hearing's workspace under the
hearing's pinned template; the effective state is ``ready`` only while nothing has changed since it was marked; every
route is the same 404 with either flag off (and with ``hearing_records`` off in a simulated production); another judge's
or jurisdiction's hearing is a 404; deleting the hearing takes its decision, and deleting its last recording day never
does. The status rule is ``tests/unit/test_decision_status.py``; the migration ``test_migration_0033_hearing_decision.py``.
"""

from __future__ import annotations

import json
import logging
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from tests.unit import test_decision_preview as preview_tests
from tests.unit import test_jurisdiction_templates_api as templates_api
from tests.unit.jurisdiction_fixtures import add_jurisdiction, add_member, add_user, client_as
from tests.unit.recording.unit.async_upload_helpers import add_job
from tests.unit.test_jurisdiction_templates_api import VALUES, complete
from transcribe_api import jurisdiction_templates
from transcribe_api.api import routes_decision
from transcribe_api.documents.decision_model import DecisionDocument
from transcribe_api.domain import decision_inputs, decisions, feature_flags, hearings
from transcribe_api.domain.models_dictation import AuditLog, JurisdictionTemplate, User
from transcribe_api.domain.models_recording import Hearing, HearingDecision, HearingDecisionVersion, HearingWorkspace
from transcribe_api.runtime import settings_dictation

pytestmark = pytest.mark.real_jurisdictions

# The fixtures of the preview's tests and of the template tests, shared by name (as test_decision_docx does).
_fresh_layout_cache = preview_tests._fresh_layout_cache
judge = preview_tests.judge
template = preview_tests.template
admin_app = templates_api.admin_app
as_admin = templates_api.as_admin
as_et_judge = templates_api.as_et_judge
et = templates_api.et
judge_app = templates_api.judge_app
stored = templates_api.stored

OCTET = preview_tests.OCTET
NOTES = "<p>Costs are reserved.</p>"
SAID = "The claim succeeds."


@pytest.fixture(autouse=True)
def stored_decisions_on(monkeypatch):
    """Both flags on, in an environment that is not production (so the retention guard of D38 lets the store through)."""
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    monkeypatch.setenv("ENVIRONMENT", "test")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    yield
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()


# --- a hearing of the judge's, with a template and what the judge has put in it ----------------------------------------


def judge_user(engine) -> User:
    with Session(engine) as session:
        return session.exec(select(User).where(User.email == "judge@example.test")).one()


def dictated_tag(template: dict) -> str:
    return next(f["tag"] for f in template["fields"] if f["type"] == "dictated")


def revision_of(engine, template: dict) -> str:
    with Session(engine) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        return jurisdiction_templates.revision_of(row.sha256, row.fields)


def make_hearing(
    engine,
    et,
    template: dict,
    *,
    values: dict | None = None,
    said: str | None = SAID,
    notes: str | None = NOTES,
    workspace: bool = True,
    pinned: bool = True,
    user: User | None = None,
    jurisdiction_id: UUID | None = None,
    metadata: dict | None = None,
) -> UUID:
    """A hearing of the judge's in the ET with the template pinned, and a workspace holding the answers, the dictation and the
    notes (the shapes of ``backend-16``)."""
    owner = user or judge_user(engine)
    transcript = (
        {f"box:{dictated_tag(template)}": [{"speaker": "Judge", "text": said, "timestamp": "10:01:02"}]} if said else {}
    )
    form_data: dict = {"template": {"id": template["id"], "values": VALUES if values is None else values}}
    if notes is not None:
        form_data["notes"] = notes
    hearing = Hearing(
        user_id=owner.id,
        jurisdiction_id=jurisdiction_id or et.id,
        metadata_=metadata if metadata is not None else {"case_reference": "1234/2026"},
        template_id=UUID(template["id"]) if pinned else None,
        template_revision=revision_of(engine, template) if pinned else None,
    )
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        if workspace:
            session.add(
                HearingWorkspace(hearing_id=hearing.id, transcript=transcript, form_data=form_data, updated_by=owner.id)
            )
            session.commit()
        return hearing.id


def set_workspace(engine, hearing_id: UUID, *, values: dict | None = None, said: str | None = None) -> None:
    """Change what the judge has put in the hearing, as a later save would."""
    with Session(engine) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        form_data = json.loads(json.dumps(workspace.form_data))
        transcript = json.loads(json.dumps(workspace.transcript))
        if values is not None:
            form_data["template"]["values"] = values
        if said is not None:
            (tag,) = transcript
            transcript[tag] = [{"speaker": "Judge", "text": said, "timestamp": "10:02:03"}]
        workspace.form_data, workspace.transcript = form_data, transcript
        session.add(workspace)
        session.commit()


def get(client, hearing_id, suffix: str = ""):
    return client.get(f"/api/decisions/{hearing_id}{suffix}")


def put(client, hearing_id):
    return client.put(f"/api/decisions/{hearing_id}")


def rows(engine) -> tuple[int, int]:
    with Session(engine) as session:
        return (
            len(session.exec(select(HearingDecision)).all()),
            len(session.exec(select(HearingDecisionVersion)).all()),
        )


def stored_row(engine, hearing_id: UUID) -> HearingDecision:
    with Session(engine) as session:
        return session.exec(select(HearingDecision).where(HearingDecision.hearing_id == hearing_id)).one()


def is_durable(engine, hearing_id: UUID) -> bool:
    with Session(engine) as session:
        return session.get(Hearing, hearing_id).durable


def audit_events(engine) -> list[str]:
    with Session(engine) as session:
        return [
            row.event_type for row in session.exec(select(AuditLog)).all() if row.event_type.startswith("decision.")
        ]


# --- notes a decision cannot take ------------------------------------------------------------------------------------------


def test_notes_longer_than_a_decision_takes_are_refused_in_words_and_kept_whole(judge, template, jurisdiction_db, et):
    """A workspace is saved with up to 8 MB of notes, a decision takes 200,000 characters: not a 500."""
    notes = "<p>" + "a" * 200_000 + "</p>"
    hearing_id = make_hearing(jurisdiction_db, et, template, notes=notes)

    for response in (get(judge, hearing_id), put(judge, hearing_id), get(judge, hearing_id, "/document")):
        assert (response.status_code, response.json()["detail"]["code"]) == (422, "notes_too_long"), response.text
        assert "aaaa" not in response.text
    assert rows(jurisdiction_db) == (0, 0)
    with Session(jurisdiction_db) as session:
        assert session.get(HearingWorkspace, hearing_id).form_data["notes"] == notes


def test_notes_of_the_most_a_decision_takes_are_in_it(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, notes="<p>" + "a " * 99_990 + "</p>")
    assert get(judge, hearing_id).status_code == 200


# --- reads write nothing (DA-7) ------------------------------------------------------------------------------------------


def test_a_read_gives_the_live_derived_document_and_writes_nothing(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    before_audit = len(_all_audit(jurisdiction_db))

    first = get(judge, hearing_id)
    second = get(judge, hearing_id)

    assert first.status_code == 200, first.text
    document = first.json()
    assert (document["state"], document["version"], document["saved_at"], document["issued_at"]) == (
        "none",
        None,
        None,
        None,
    )
    assert document["gaps"] == [] and document["incomplete"] is False
    assert second.json() == document
    assert first.headers["Cache-Control"] == "no-store"
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, hearing_id) is False
    assert len(_all_audit(jurisdiction_db)) == before_audit


def test_the_document_is_built_from_the_workspace_under_the_hearings_pin(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)

    document = get(judge, hearing_id).json()

    assert document["template"]["id"] == template["id"]
    assert document["template"]["revision"] == revision_of(jurisdiction_db, template)
    texts = {tag: [p["text"] for p in block["paragraphs"]] for tag, block in document["blocks"].items()}
    assert texts[dictated_tag(template)] == [SAID, "Costs are reserved."]
    assert texts["Reference"] == ["1234/2026"]
    assert texts["Party1"] == ["A Smith"]


def test_the_answers_come_from_the_workspace_and_a_missing_one_is_a_gap(judge, template, jurisdiction_db, et):
    values = {k: v for k, v in VALUES.items() if k != "Party1"}
    hearing_id = make_hearing(jurisdiction_db, et, template, values=values, said=None, notes=None)

    document = get(judge, hearing_id).json()

    assert document["incomplete"] is True
    assert {(g["tag"], g["kind"]) for g in document["gaps"]} == {
        ("Party1", "question"),
        (dictated_tag(template), "dictated"),
    }
    assert document["notice"] == "DRAFT – incomplete"


def test_a_hearing_with_no_workspace_is_all_gaps_and_still_reads(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, workspace=False)

    response = get(judge, hearing_id)

    assert response.status_code == 200
    assert response.json()["incomplete"] is True
    assert rows(jurisdiction_db) == (0, 0)


def test_a_hearing_with_no_template_is_409_no_template_and_a_put_stores_nothing(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, pinned=False)

    read = get(judge, hearing_id)
    made = put(judge, hearing_id)

    for refused in (read, made):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "no_template")
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, hearing_id) is False


def test_a_pin_that_cannot_be_resolved_is_404_template_not_available(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    with Session(jurisdiction_db) as session:
        hearing = session.get(Hearing, hearing_id)
        hearing.template_revision = "0" * 32
        session.add(hearing)
        session.commit()

    for refused in (get(judge, hearing_id), put(judge, hearing_id), get(judge, hearing_id, "/document")):
        assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "template_not_available")
    assert rows(jurisdiction_db) == (0, 0)


def test_a_template_switched_off_but_in_the_history_still_builds_the_decision(
    judge, template, jurisdiction_db, et, as_admin
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert put(judge, hearing_id).status_code == 201

    switched_off = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, stage="draft")
    )
    assert switched_off.status_code == 200, switched_off.text

    started = get(judge, hearing_id)
    live_derived = make_hearing(jurisdiction_db, et, template)

    assert started.status_code == 200, started.text
    assert started.json()["state"] == "draft"
    assert started.json()["template"]["name"] == template["name"]
    assert get(judge, live_derived).status_code == 200  # a hearing pinned to the version it started with still reads


# --- PUT: the explicit, idempotent create --------------------------------------------------------------------------------


def test_put_starts_the_decision_at_version_1_and_is_idempotent(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)

    first = put(judge, hearing_id)
    again = put(judge, hearing_id)

    assert (first.status_code, again.status_code) == (201, 200)
    document = first.json()
    assert (document["state"], document["version"]) == ("draft", 1)
    assert document["saved_at"] is not None and document["issued_at"] is None
    again_document = again.json()
    for key in ("state", "version", "blocks", "gaps", "template"):
        assert again_document[key] == document[key]
    assert rows(jurisdiction_db) == (1, 1)
    row = stored_row(jurisdiction_db, hearing_id)
    assert (row.status, row.version, row.ready_hash, row.gap_count, row.edits, row.quotes) == (
        "draft",
        1,
        None,
        0,
        {},
        [],
    )
    assert (row.template_id, row.template_revision) == (UUID(template["id"]), revision_of(jurisdiction_db, template))
    with Session(jurisdiction_db) as session:
        (version,) = session.exec(select(HearingDecisionVersion)).all()
    assert (version.number, version.kind, version.locked) == (1, "started", False)
    assert version.summary == [f"Draft started from “{template['name']}”"]
    assert version.snapshot["template"]["revision"] == row.template_revision
    assert version.snapshot["answers"] == VALUES
    assert (
        version.snapshot["word_counts"][dictated_tag(template)] == 6
    )  # "The claim succeeds." and "Costs are reserved."
    assert version.snapshot["document"]["layout"] == []  # the layout is the template file's, found by its hash


def test_a_put_that_loses_the_race_for_the_first_row_is_200_with_the_one_row(
    judge, template, jurisdiction_db, et, monkeypatch
):
    """Two first PUTs at once (a double click, a strict-mode double fetch): both see no row, the second meets the unique
    ``hearing_id`` at the flush. It must answer the existing decision (200), not 500, and leave one row."""
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert put(judge, hearing_id).status_code == 201
    real = decisions.decision_row
    calls = []

    def blind_the_first_time(*args, **kwargs):
        calls.append(True)
        return None if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(decisions, "decision_row", blind_the_first_time)

    again = put(judge, hearing_id)

    assert again.status_code == 200, again.text
    assert (again.json()["state"], again.json()["version"]) == ("draft", 1)
    assert rows(jurisdiction_db) == (1, 1)


def test_the_first_put_makes_the_hearing_durable_and_a_read_after_it_still_writes_nothing(
    judge, template, jurisdiction_db, et
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    assert is_durable(jurisdiction_db, hearing_id) is False

    put(judge, hearing_id)
    count = rows(jurisdiction_db)
    document = get(judge, hearing_id).json()
    get(judge, hearing_id)

    assert is_durable(jurisdiction_db, hearing_id) is True
    assert (document["state"], document["version"]) == ("draft", 1)
    assert rows(jurisdiction_db) == count


def test_a_gap_count_is_stored_with_the_decision(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, values={}, said=None, notes=None)

    document = put(judge, hearing_id).json()

    assert document["incomplete"] is True
    assert stored_row(jurisdiction_db, hearing_id).gap_count == len(document["gaps"]) > 0


def test_a_stored_decision_keeps_the_template_it_started_with_when_the_hearing_is_pinned_elsewhere(
    judge, template, jurisdiction_db, et
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    put(judge, hearing_id)
    with Session(jurisdiction_db) as session:  # the judge pins another revision since (the next write follows it)
        hearing = session.get(Hearing, hearing_id)
        hearing.template_revision = "f" * 32
        session.add(hearing)
        session.commit()

    document = get(judge, hearing_id).json()

    assert document["template"]["revision"] == revision_of(jurisdiction_db, template)
    assert document["state"] == "draft"


def test_a_stored_decision_is_built_with_its_edits_and_quotes_applied(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    put(judge, hearing_id)
    tag = dictated_tag(template)
    quote = {
        "id": "q1",
        "recording_id": str(uuid4()),
        "segment_id": "s1",
        "start_time": 12.5,
        "speaker": "Witness",
        "text": "I was there",
        "section_tag": tag,
    }
    with Session(jurisdiction_db) as session:
        row = session.exec(select(HearingDecision)).one()
        row.edits = {tag: {"paragraphs": [{"text": "Edited by the judge."}], "edited_at": "2026-12-20T10:00:00+00:00"}}
        row.quotes = [quote]
        session.add(row)
        session.commit()

    document = get(judge, hearing_id).json()

    # The quote prints under the box's own (edited) paragraphs, as ``<speaker> said: “<text>”`` (decision-8, DA-15).
    assert [p["text"] for p in document["blocks"][tag]["paragraphs"]] == [
        "Edited by the judge.",
        "Witness said: “I was there”",
    ]
    assert document["blocks"][tag]["edited"] is True
    assert [q["id"] for q in document["quotes"]] == ["q1"]


# --- effective state (DA-13) -----------------------------------------------------------------------------------------------


def _mark_ready_in_the_row(engine, client, hearing_id: UUID) -> None:
    """A stored ``ready`` the way the status route would leave it (that route is decision-5b's)."""
    document = DecisionDocument.model_validate(get(client, hearing_id).json())
    with Session(engine) as session:
        row = session.exec(select(HearingDecision)).one()
        row.status, row.ready_hash = "ready", decisions.content_hash(document)
        session.add(row)
        session.commit()


def test_a_ready_decision_reads_ready_until_an_answer_changes(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    put(judge, hearing_id)
    _mark_ready_in_the_row(jurisdiction_db, judge, hearing_id)

    assert get(judge, hearing_id).json()["state"] == "ready"

    set_workspace(jurisdiction_db, hearing_id, values={**VALUES, "Party1": "A Different Name"})

    assert get(judge, hearing_id).json()["state"] == "draft"
    assert stored_row(jurisdiction_db, hearing_id).status == "ready"  # a read corrects nothing in the row


def test_a_ready_decision_reads_draft_when_the_dictation_or_a_quote_or_the_template_changes(
    judge, template, jurisdiction_db, et
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    put(judge, hearing_id)
    _mark_ready_in_the_row(jurisdiction_db, judge, hearing_id)
    tag = dictated_tag(template)

    set_workspace(jurisdiction_db, hearing_id, said="Something else was said.")
    assert get(judge, hearing_id).json()["state"] == "draft"
    set_workspace(jurisdiction_db, hearing_id, said=SAID)
    assert get(judge, hearing_id).json()["state"] == "ready"

    with Session(jurisdiction_db) as session:
        row = session.exec(select(HearingDecision)).one()
        row.quotes = [
            {
                "id": "q1",
                "recording_id": str(uuid4()),
                "segment_id": "s",
                "start_time": 1.0,
                "speaker": "W",
                "text": "t",
                "section_tag": tag,
            }
        ]
        session.add(row)
        session.commit()
    assert get(judge, hearing_id).json()["state"] == "draft"


def test_the_content_hash_is_of_the_paragraph_texts_the_quote_ids_and_the_revision():
    base = DecisionDocument.model_validate(
        {
            "template": {"id": "t", "name": "N", "revision": "r1"},
            "layout": [],
            "blocks": {"A": _block("A", "one"), "B": _block("B", "two", "three")},
            "quotes": [],
        }
    )
    same_with_other_state = base.model_copy(update={"state": "ready", "version": 9, "saved_at": "x"})
    other_text = DecisionDocument.model_validate(
        {**base.model_dump(mode="json"), "blocks": {"A": _block("A", "ONE"), "B": _block("B", "two", "three")}}
    )
    other_revision = base.model_copy(update={"template": base.template.model_copy(update={"revision": "r2"})})
    with_quote = DecisionDocument.model_validate(
        {
            **base.model_dump(mode="json"),
            "quotes": [
                {
                    "id": "q",
                    "recording_id": "r",
                    "segment_id": "s",
                    "start_time": 1,
                    "speaker": "W",
                    "text": "t",
                    "section_tag": "A",
                }
            ],
        }
    )

    hashes = {decisions.content_hash(d) for d in (base, other_text, other_revision, with_quote)}

    assert decisions.content_hash(base) == decisions.content_hash(same_with_other_state)
    assert len(hashes) == 4
    assert len(decisions.content_hash(base)) == 64


def _block(tag: str, *paragraphs: str) -> dict:
    return {
        "tag": tag,
        "label": tag,
        "kind": "dictated",
        "source": {"kind": "notes", "text": tag, "section_index": 0},
        "state": "filled",
        "paragraphs": [{"text": p} for p in paragraphs],
    }


def test_the_effective_state_table():
    effective = decisions.effective_state
    assert effective("draft", None, "h") == "draft"
    assert effective("draft", "h", "h") == "draft"  # a draft stays a draft whatever its hash
    assert effective("ready", "h", "h") == "ready"
    assert effective("ready", "h", "other") == "draft"
    assert effective("ready", None, "h") == "draft"
    assert effective("issued", "h", "other") == "issued"
    assert effective("issued", None, "h") == "issued"


# --- load_working_data: the one seam to the hearing store -------------------------------------------------------------------


def test_the_working_data_is_the_pin_the_values_the_sections_and_the_notes(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    user = judge_user(jurisdiction_db)
    with Session(jurisdiction_db) as session:
        data = decision_inputs.load_working_data(session, hearing_id, _as_user(user), jurisdiction_id=et.id)

    assert data is not None
    assert (data.template_id, data.template_revision) == (UUID(template["id"]), revision_of(jurisdiction_db, template))
    assert data.values == VALUES
    assert data.sections == {f"box:{dictated_tag(template)}": [SAID]}
    assert data.notes == NOTES


def test_the_hearings_pin_is_authoritative_and_the_workspaces_copy_of_it_is_not_trusted(
    judge, template, jurisdiction_db, et
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    other = str(uuid4())
    with Session(jurisdiction_db) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        workspace.form_data = {
            **workspace.form_data,
            "template": {**workspace.form_data["template"], "id": other, "revision": "x"},
        }
        session.add(workspace)
        session.commit()
        data = decision_inputs.load_working_data(session, hearing_id, _as_user(judge_user(jurisdiction_db)))

    assert data.template_id == UUID(template["id"])
    assert data.template_revision == revision_of(jurisdiction_db, template)
    assert data.values == VALUES


def test_the_working_data_of_a_hearing_with_no_workspace_is_empty(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template, workspace=False)

    with Session(jurisdiction_db) as session:
        data = decision_inputs.load_working_data(session, hearing_id, _as_user(judge_user(jurisdiction_db)))

    assert (data.values, data.sections, data.notes) == ({}, {}, None)
    assert data.template_id == UUID(template["id"])


def test_the_working_data_is_none_for_another_judge_another_jurisdiction_or_no_hearing(
    judge, template, jurisdiction_db, et
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    other = add_user(jurisdiction_db, "someone-else@example.test")
    with Session(jurisdiction_db) as session:
        assert decision_inputs.load_working_data(session, hearing_id, _as_user(other)) is None
        assert decision_inputs.load_working_data(session, uuid4(), _as_user(judge_user(jurisdiction_db))) is None
        assert (
            decision_inputs.load_working_data(
                session, hearing_id, _as_user(judge_user(jurisdiction_db)), jurisdiction_id=uuid4()
            )
            is None
        )


def test_odd_shapes_in_a_workspace_are_left_out_not_trusted(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    with Session(jurisdiction_db) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        workspace.form_data = {
            "notes": 7,
            "template": {
                "values": {
                    "Reference": "R",
                    "Party1": {"nested": 1},
                    "Party1Title": ["a", 2],
                    "Party2": None,
                    "Ok": True,
                }
            },
        }
        workspace.transcript = {"a": "not a list", "b": [{"text": "kept"}, {"text": 3}, "loose", {"nope": 1}]}
        session.add(workspace)
        session.commit()
        data = decision_inputs.load_working_data(session, hearing_id, _as_user(judge_user(jurisdiction_db)))

    assert data.values == {"Reference": "R", "Party2": None, "Ok": True}
    assert data.sections == {"b": ["kept"]}
    assert data.notes is None


def test_answers_and_dictation_for_boxes_the_pinned_version_does_not_have_are_left_out_of_the_inputs(
    judge, template, jurisdiction_db, et
):
    hearing_id = make_hearing(jurisdiction_db, et, template, values={**VALUES, "NotABoxHere": "x"})
    with Session(jurisdiction_db) as session:
        workspace = session.get(HearingWorkspace, hearing_id)
        workspace.transcript = {**workspace.transcript, "box:gone_section": [{"text": "orphaned"}]}
        session.add(workspace)
        session.commit()
        data = decision_inputs.load_working_data(session, hearing_id, _as_user(judge_user(jurisdiction_db)))
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        fields = jurisdiction_templates.fields_of(row)

    inputs = data.inputs_for(UUID(template["id"]), "r", fields)

    assert "NotABoxHere" not in inputs.values
    assert set(inputs.sections or {}) == {dictated_tag(template)}
    assert inputs.transcript == [SAID]


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        # what the web app saves for a template with several dictated boxes
        ({"box:Facts": ["f"], "box:Law": ["l"]}, {"Facts": ["f"], "Law": ["l"]}),
        # dictated before the template was chosen: it joins the first box, before that box's own
        ({"box:Facts": ["f"], "background": ["b"], "evidence": []}, {"Facts": ["b", "f"]}),
        # another template's box is not printed
        ({"box:Gone": ["g"], "box:Law": ["l"]}, {"Law": ["l"]}),
        ({}, {}),
    ],
)
def test_dictation_is_read_by_the_keys_the_web_app_saves_it_under(saved, expected):
    assert decision_inputs._by_box(saved, ["Facts", "Law"]) == expected


def test_one_dictated_box_takes_the_general_section_and_no_box_takes_nothing():
    assert decision_inputs._by_box({"background": ["b"]}, ["Reasons"]) == {"Reasons": ["b"]}
    assert decision_inputs._by_box({"background": ["b"], "box:Facts": ["f"]}, []) == {}


def _as_user(user: User):
    from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser

    return AuthenticatedUser(db_user=user)


# --- who may read, and which hearing ------------------------------------------------------------------------------------


def test_another_judges_hearing_is_404_on_every_route_and_nothing_is_written(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    stranger = client_as(judge.app, jurisdiction_db, other)
    stranger.headers["X-Jurisdiction"] = "ET"

    responses = [
        get(stranger, hearing_id),
        put(stranger, hearing_id),
        get(stranger, hearing_id, "/document"),
        stranger.post(
            f"/api/decisions/{hearing_id}/status", content=json.dumps({"to": "ready", "version": 1}), headers=OCTET
        ),
        get(stranger, uuid4()),
    ]

    for response in responses:
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == {"code": "hearing_not_found", "message": "Hearing not found"}
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, hearing_id) is False


def test_another_jurisdictions_hearing_is_404(judge, template, jurisdiction_db, et):
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    me = judge_user(jurisdiction_db)
    add_member(jurisdiction_db, me, iac)
    elsewhere = make_hearing(jurisdiction_db, et, template, jurisdiction_id=iac.id)

    for response in (get(judge, elsewhere), put(judge, elsewhere), get(judge, elsewhere, "/document")):
        assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_not_found")
    assert rows(jurisdiction_db) == (0, 0)


def test_a_refused_hearing_is_recorded_as_the_hearing_records_do(judge, template, jurisdiction_db, et):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    stranger = client_as(judge.app, jurisdiction_db, other)
    stranger.headers["X-Jurisdiction"] = "ET"

    get(stranger, hearing_id)

    events = [row.event_type for row in _all_audit(jurisdiction_db)]
    assert "ACCESS_DENIED" in events, events


def test_a_job_from_before_hearings_has_no_template_so_no_decision_and_is_not_stored(
    judge, template, jurisdiction_db, et
):
    legacy_id = uuid4()
    add_job(jurisdiction_db, id=legacy_id, user_id=judge_user(jurisdiction_db).id, jurisdiction_id=et.id)

    for response in (get(judge, legacy_id), put(judge, legacy_id)):
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "no_template"
    with Session(jurisdiction_db) as session:
        assert session.get(Hearing, legacy_id) is None  # a read, or a put that was refused, stored nothing
    assert rows(jurisdiction_db) == (0, 0)


# --- the flags (D33, D38): every route is the same 404 --------------------------------------------------------------------

STORE_ROUTES = [
    ("GET", "/api/decisions/{h}", None),
    ("PUT", "/api/decisions/{h}", None),
    ("GET", "/api/decisions/{h}/document", None),
    ("POST", "/api/decisions/{h}/status", json.dumps({"to": "ready", "version": 1})),
    ("PUT", "/api/decisions/{h}/blocks/Jurisdiction", json.dumps({"paragraphs": ["Mine."], "version": None})),
    ("DELETE", "/api/decisions/{h}/blocks/Jurisdiction/edit", None),
    ("GET", "/api/decisions/{h}/versions", None),
    ("GET", "/api/decisions/{h}/versions/1", None),
    ("POST", "/api/decisions/{h}/versions", None),
    ("POST", "/api/decisions/{h}/versions/1/restore", json.dumps({"version": 1})),
    (
        "POST",
        "/api/decisions/{h}/quotes",
        json.dumps({"job_id": "00000000-0000-4000-8000-000000000001", "segment_id": "s1"}),
    ),
    ("DELETE", "/api/decisions/{h}/quotes/q1", None),
]


def _call(client, method: str, path: str, body, hearing_id):
    url = path.format(h=hearing_id)
    if body is None:
        return client.request(method, url)
    return client.request(method, url, content=body, headers=OCTET)


def test_the_stored_routes_are_exactly_the_ones_the_tests_loop_over():
    declared = {
        (method, "/api" + route.path.replace("{hearing_id}", "{h}"))
        for route in routes_decision.router.routes
        for method in route.methods
        if "{hearing_id}" in route.path
    }
    # The block routes carry a box's tag in their path, the version routes a number and the quote route an id: the tests
    # call them with one.
    assert declared == {
        (
            method,
            path.replace("/Jurisdiction", "/{tag}")
            .replace("/versions/1", "/versions/{number}")
            .replace("/quotes/q1", "/quotes/{quote_id}"),
        )
        for method, path, _ in STORE_ROUTES
    }


def _store_gate_on(route) -> bool:
    return any(getattr(c, "__name__", "") == "require_decision_store" for c in _calls(route))


def _calls(route) -> list:
    stack, found = [route.dependant], []
    while stack:
        dependant = stack.pop()
        found.append(dependant.call)
        stack.extend(dependant.dependencies)
    return found


def test_every_route_of_a_stored_decision_declares_the_store_gate():
    for route in routes_decision.router.routes:
        if "{hearing_id}" in route.path:
            assert _store_gate_on(route), route.path


@pytest.mark.parametrize("method, path, body", STORE_ROUTES)
def test_with_decision_tab_off_every_route_is_404_and_reads_and_writes_nothing(
    method, path, body, judge, template, jurisdiction_db, et, monkeypatch
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("DECISION_TAB", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()

    refused = _call(judge, method, path, body, hearing_id)
    unknown = _call(judge, method, path, body, uuid4())

    assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "decision_tab_off")
    assert refused.json() == unknown.json()
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, hearing_id) is False


@pytest.mark.parametrize("method, path, body", STORE_ROUTES)
def test_with_hearing_records_off_in_a_simulated_production_every_route_is_404(
    method, path, body, judge, template, jurisdiction_db, et, monkeypatch
):
    """decision_tab is on and so is the hearing_records flag, but this is production and the retention rule is not agreed
    (D38): nothing is read or written."""
    hearing_id = make_hearing(jurisdiction_db, et, template)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    assert feature_flags.is_decision_tab_enabled() and not feature_flags.is_hearing_records_enabled()

    refused = _call(judge, method, path, body, hearing_id)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (404, "decision_tab_off")
    assert rows(jurisdiction_db) == (0, 0)
    assert is_durable(jurisdiction_db, hearing_id) is False


def test_with_the_retention_rule_agreed_in_production_the_store_works(
    judge, template, jurisdiction_db, et, monkeypatch
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "true")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()

    assert put(judge, hearing_id).status_code == 201


def test_with_hearing_records_off_in_any_environment_the_store_is_404(
    judge, template, jurisdiction_db, et, monkeypatch
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "false")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()

    assert put(judge, hearing_id).status_code == 404
    assert rows(jurisdiction_db) == (0, 0)


# --- deleting a hearing, and the last day of one (D4) -------------------------------------------------------------------------


@pytest.fixture
def foreign_keys_on(jurisdiction_db):
    """SQLite enforcing foreign keys as Postgres does (the engine holds one connection)."""
    with jurisdiction_db.connect() as connection:
        connection.execute(text("PRAGMA foreign_keys=ON"))
        connection.commit()
    yield
    with jurisdiction_db.connect() as connection:
        connection.execute(text("PRAGMA foreign_keys=OFF"))
        connection.commit()


def test_deleting_the_hearing_row_removes_the_decision_and_its_versions_by_the_cascade(
    judge, template, jurisdiction_db, et, foreign_keys_on
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    put(judge, hearing_id)
    assert rows(jurisdiction_db) == (1, 1)

    with Session(jurisdiction_db) as session:
        session.execute(text("DELETE FROM hearing WHERE id = :id"), {"id": hearing_id.hex})
        session.commit()

    assert rows(jurisdiction_db) == (0, 0)


def test_deleting_a_hearing_with_the_records_function_reports_and_removes_the_decision(
    judge, template, jurisdiction_db, et
):
    hearing_id = make_hearing(jurisdiction_db, et, template)
    other = make_hearing(jurisdiction_db, et, template)
    put(judge, hearing_id)
    put(judge, other)

    with Session(jurisdiction_db) as session:
        deleted = hearings.delete_hearing_records(session, hearing_id)

    assert deleted is not None and deleted.decision is True
    assert deleted.as_detail()["decision"] is True
    assert rows(jurisdiction_db) == (1, 1)  # only the other hearing's decision is left
    with Session(jurisdiction_db) as session:
        assert session.get(Hearing, hearing_id) is None
        assert session.exec(select(HearingDecision)).one().hearing_id == other
        bare = make_hearing(jurisdiction_db, et, template, workspace=False)
        assert hearings.delete_hearing_records(session, bare).decision is False


def test_deleting_a_hearing_locks_its_decision_before_deleting_its_versions(judge, template, jurisdiction_db, et):
    """A save holds the decision row while it writes into the working version: the delete takes them in the same order
    (workspace, decision, versions), so the two never wait on each other. (SQLite leaves ``FOR UPDATE`` out of the SQL
    it runs, so the statements are read as the ORM is given them.)"""
    from sqlalchemy import event

    hearing_id = make_hearing(jurisdiction_db, et, template)
    put(judge, hearing_id)
    seen: list[tuple[str, bool]] = []

    with Session(jurisdiction_db) as session:

        @event.listens_for(session, "do_orm_execute")
        def record(state):
            statement = state.statement
            tables = {t.name for t in getattr(statement, "get_final_froms", list)()} | (
                {statement.table.name} if getattr(statement, "table", None) is not None else set()
            )
            locked = getattr(statement, "_for_update_arg", None) is not None
            for name in tables:
                kind = "Select" if type(statement).__name__.startswith("Select") else type(statement).__name__
            seen.append((f"{kind}:{name}", locked))

        assert hearings.delete_hearing_records(session, hearing_id) is not None

    locked = seen.index(("Select:hearing_decision", True))
    versions_deleted = seen.index(("Delete:hearing_decision_version", False))
    assert locked < versions_deleted


def test_deleting_the_last_day_of_a_hearing_that_holds_a_decision_keeps_the_hearing_and_the_decision(
    judge, template, jurisdiction_db, et
):
    kept = make_hearing(jurisdiction_db, et, template, workspace=False)
    control = make_hearing(jurisdiction_db, et, template, workspace=False)
    assert put(judge, kept).status_code == 201

    with Session(jurisdiction_db) as session:
        assert hearings.delete_hearing_if_empty(session, kept) is False  # durable: it holds the judge's decision
        assert hearings.delete_hearing_if_empty(session, control) is True  # a hearing with nothing of the judge's goes
        assert session.get(Hearing, kept) is not None
        assert session.get(Hearing, control) is None
    assert rows(jurisdiction_db) == (1, 1)


# --- the Word file ------------------------------------------------------------------------------------------------------------


def test_the_stored_decisions_file_is_made_from_its_contents_and_named_from_the_hearings_case_reference(
    judge, template, jurisdiction_db, et, tmp_path, monkeypatch
):
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    hearing_id = make_hearing(jurisdiction_db, et, template, metadata={"case_reference": "PA/01234/2026"})
    put(judge, hearing_id)
    tag = dictated_tag(template)
    with Session(jurisdiction_db) as session:
        row = session.exec(select(HearingDecision)).one()
        row.edits = {
            tag: {"paragraphs": [{"text": "A sentence only the edit holds."}], "edited_at": "2026-12-20T10:00:00+00:00"}
        }
        session.add(row)
        session.commit()

    response = get(judge, hearing_id, "/document")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "PA-01234-2026 decision.docx" in response.headers["content-disposition"]
    from tests.unit.template_docx import document_text

    assert any("A sentence only the edit holds." in line for line in document_text(response.content))
    assert not (tmp_path / "out").exists() or list((tmp_path / "out").iterdir()) == []
    assert audit_events(jurisdiction_db) == ["decision.export"]
    with Session(jurisdiction_db) as session:
        (export,) = [r for r in session.exec(select(AuditLog)).all() if r.event_type == "decision.export"]
    assert export.object_type == "hearing" and export.object_id == str(hearing_id)
    assert export.detail == {"incomplete": False, "version": 1}


def test_a_hearing_with_no_stored_decision_downloads_the_live_derived_document_and_stores_nothing(
    judge, template, jurisdiction_db, et, tmp_path, monkeypatch
):
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    hearing_id = make_hearing(jurisdiction_db, et, template, values={}, said=None, notes=None)

    response = get(judge, hearing_id, "/document")

    assert response.status_code == 200
    assert "(draft)" in response.headers["content-disposition"]  # incomplete: DA-9
    assert rows(jurisdiction_db) == (0, 0)
    with Session(jurisdiction_db) as session:
        (export,) = [r for r in session.exec(select(AuditLog)).all() if r.event_type == "decision.export"]
    assert export.detail == {"incomplete": True, "version": None}


def test_a_judge_who_may_not_export_documents_is_refused_the_stored_file(
    judge, template, jurisdiction_db, et, monkeypatch, tmp_path
):
    from transcribe_api.domain.auth import permissions as perms

    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    monkeypatch.setitem(
        perms.ROLE_PERMISSIONS, perms.ROLE_JUDGE, perms.ROLE_PERMISSIONS[perms.ROLE_JUDGE] - {"documents.export"}
    )
    hearing_id = make_hearing(jurisdiction_db, et, template)

    assert get(judge, hearing_id, "/document").status_code == 403
    assert get(judge, hearing_id).status_code == 200  # reading the decision is not exporting it


# --- no judge text in logs or audit -------------------------------------------------------------------------------------------

SEEDED = "Seeded dictation SECRETWORDS about the appellant"
SEEDED_NOTES = "<p>Seeded notes SECRETNOTES</p>"


def _all_audit(engine) -> list[AuditLog]:
    with Session(engine) as session:
        return list(session.exec(select(AuditLog)).all())


def test_nothing_the_judge_wrote_is_in_the_logs_or_the_audit_rows(
    judge, template, jurisdiction_db, et, caplog, tmp_path, monkeypatch
):
    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    hearing_id = make_hearing(
        jurisdiction_db, et, template, values={**VALUES, "Party1": "SECRETNAME Smith"}, said=SEEDED, notes=SEEDED_NOTES
    )

    with caplog.at_level(logging.DEBUG):
        put(judge, hearing_id)
        get(judge, hearing_id)
        get(judge, hearing_id, "/document")
        get(judge, uuid4())
        judge.post(
            f"/api/decisions/{hearing_id}/status", content=json.dumps({"to": "ready", "version": 1}), headers=OCTET
        )

    for word in ("SECRETWORDS", "SECRETNOTES", "SECRETNAME"):
        assert word not in caplog.text, word
        assert not any(
            word in json.dumps(r.detail or {}) + json.dumps(r.object_id or "") for r in _all_audit(jurisdiction_db)
        )
    assert "decision.export" in audit_events(jurisdiction_db)

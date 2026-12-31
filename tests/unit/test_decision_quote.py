"""DIAAT-545, DIAAT-562, DIAAT-554 (DA-12, DA-13, DA-15): quoting a passage of the recording in the decision
(``POST /api/decisions/{hearing_id}/quotes``, ``DELETE /{hearing_id}/quotes/{quote_id}``, ``domain/decisions.add_quote`` and
``remove_quote``, ``documents/decision_preview`` placing the quotes).

On SQLite through the real application with a real uploaded template and real recording days: the body is ids only and the
server reads the passage (its corrected words are kept as a snapshot); the recording must be one of the hearing's days and the
passage one of its speech; the quote goes under the box labelled "Evidence" (any case), else the first dictated box, as one
paragraph below the box's own; a repeat is the same quote; a ready decision reads back as draft after an add or a remove; an
issued one refuses both; a merged passage keeps its words and its time and says it is gone; the quote's words are in the Word
file and the time is not; nothing the speakers said is in the logs or the audit rows.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlmodel import Session, select

from tests.unit import test_decision_status as status_tests
from tests.unit import test_decision_store as store
from tests.unit.jurisdiction_fixtures import add_jurisdiction
from tests.unit.recording.unit.async_upload_helpers import add_job
from tests.unit.test_decision_store import (
    OCTET,
    _all_audit,
    dictated_tag,
    get,
    is_durable,
    judge_user,
    make_hearing,
    put,
    rows,
    stored_row,
)
from tests.unit.test_jurisdiction_templates_api import SECTIONS_TEMPLATE, complete, upload
from transcribe_api.api import routes_decision
from transcribe_api.documents import decision_preview
from transcribe_api.documents import uploaded_templates as t
from transcribe_api.documents.decision_model import DecisionDocument, Quote
from transcribe_api.domain import decisions, feature_flags, transcript_entries
from transcribe_api.domain.jurisdictions import JurisdictionFeatures, JurisdictionSettings
from transcribe_api.domain.models_dictation import Jurisdiction
from transcribe_api.domain.models_recording import HearingDecisionVersion, JobStatus, SpeechBatchJob
from transcribe_api.runtime import settings_dictation, settings_recording

pytestmark = pytest.mark.real_jurisdictions

# The fixtures of the store's and the status tests, shared by name.
_fresh_layout_cache = store._fresh_layout_cache
stored_decisions_on = store.stored_decisions_on
judge = store.judge
template = store.template
admin_app = store.admin_app
as_admin = store.as_admin
as_et_judge = store.as_et_judge


@pytest.fixture
def et(jurisdiction_db):
    return add_jurisdiction(
        jurisdiction_db,
        "ET",
        settings=JurisdictionSettings(features=JurisdictionFeatures(hearing_recordings=True)).model_dump(),
    )


judge_app = store.judge_app
stored = store.stored
complete_hearing = status_tests.complete_hearing
versions = status_tests.versions
status = status_tests.status
decision_audit = status_tests.decision_audit

SPEAKER_WORDS = "SECRETSPEECH the appellant was at home"
BASE = ["The claim succeeds.", "Costs are reserved."]  # the box's own paragraphs: the dictation, then the typed notes
NOON = 829.0  # 13:49


def segment(id_: str | None, text: str, start: float = NOON, *, speaker: str = "Witness", **more) -> dict:
    return {
        "id": id_,
        "speaker": speaker,
        "text": text,
        "start_time": start,
        "end_time": start + 5,
        "confidence": 0.9,
        **more,
    }


def add_day(engine, et, hearing_id: UUID, entries: list[dict], *, day: date = date(2026, 12, 18)) -> SpeechBatchJob:
    """One recording day of the hearing, transcribed."""
    return add_job(
        engine,
        hearing_id=hearing_id,
        user_id=judge_user(engine).id,
        jurisdiction_id=et.id,
        status=JobStatus.SUCCEEDED,
        dialogue_entries=entries,
        hearing_date=day,
    )


def set_entries(engine, job_id: UUID, entries: list[dict]) -> None:
    with Session(engine) as session:
        job = session.get(SpeechBatchJob, job_id)
        job.dialogue_entries = entries
        session.add(job)
        session.commit()


def quote(client, hearing_id, job_id, segment_id, **body):
    payload = {"job_id": str(job_id), "segment_id": segment_id, **body}
    return client.post(f"/api/decisions/{hearing_id}/quotes", content=json.dumps(payload), headers=OCTET)


def unquote(client, hearing_id, quote_id):
    return client.delete(f"/api/decisions/{hearing_id}/quotes/{quote_id}")


def edit(client, hearing_id, tag: str, paragraphs: list[str], version: int | None):
    body = json.dumps({"paragraphs": paragraphs, "version": version})
    return client.put(f"/api/decisions/{hearing_id}/blocks/{tag}", content=body, headers=OCTET)


def create(client, hearing_id) -> dict:
    """ "Create version": the working version is kept, and the next save starts a new one (DIAAT-543)."""
    response = client.post(f"/api/decisions/{hearing_id}/versions")
    assert response.status_code == 200, response.text
    return response.json()


def texts(document: dict, tag: str) -> list[str]:
    return [p["text"] for p in document["blocks"][tag]["paragraphs"]]


def code_of(response) -> tuple[int, str]:
    assert "detail" in response.json(), response.text
    return response.status_code, response.json()["detail"]["code"]


@pytest.fixture
def hearing(judge, template, jurisdiction_db, et):
    """A complete hearing on the default template (one dictated box, "JudgmentText"), no stored decision yet, with one
    transcribed day holding three passages."""
    hearing_id = make_hearing(jurisdiction_db, et, template)
    job = add_day(
        jurisdiction_db,
        et,
        hearing_id,
        [
            segment("seg-1", SPEAKER_WORDS, NOON),
            segment("seg-2", "I left at six.", 900.5, speaker="Judge"),
            segment("seg-3", "A third passage.", 1000.0),
        ],
    )
    return hearing_id, job


@pytest.fixture
def sections(template, as_admin, jurisdiction_db, et):
    """A maker of a template with three dictated boxes (Background, Findings, Decision); ``evidence`` renames one of them."""

    def make(*, evidence: str | None = None):
        uploaded = upload(as_admin, data=SECTIONS_TEMPLATE, name="Sections.docx").json()
        body = complete(uploaded)
        body["fields"] = [
            {
                **f,
                "type": "dictated" if f["tag"] in ("Background", "Findings", "Decision") else "text",
                "required": False,
                **({"label": evidence} if evidence and f["tag"] == "Findings" else {}),
            }
            for f in body["fields"]
        ]
        saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{uploaded['id']}", json=body)
        assert saved.status_code == 200, saved.text
        return saved.json()

    return make


def sections_hearing(engine, et, template: dict, **more) -> tuple[UUID, SpeechBatchJob]:
    hearing_id = make_hearing(engine, et, template, values={"Reference": "ET/1"}, **more)
    return hearing_id, add_day(engine, et, hearing_id, [segment("seg-1", "Evidence words.")])


# --- the body is ids only -----------------------------------------------------------------------------------------------------


def test_the_body_is_ids_only_and_a_body_with_text_is_refused_and_nothing_is_stored(judge, jurisdiction_db, hearing):
    hearing_id, job = hearing

    for extra in ({"text": "Words the client made up"}, {"speaker": "Someone"}, {"start_time": 1.0}):
        refused = quote(judge, hearing_id, job.id, "seg-1", **extra)
        assert refused.status_code == 422, refused.text
    for body in (
        {"segment_id": "seg-1"},
        {"job_id": str(job.id)},
        {"job_id": "not-a-uuid", "segment_id": "seg-1"},
        {"job_id": str(job.id), "segment_id": ""},
        {"job_id": str(job.id), "segment_id": 5},
    ):
        refused = judge.post(f"/api/decisions/{hearing_id}/quotes", content=json.dumps(body), headers=OCTET)
        assert refused.status_code == 422, (body, refused.text)
    assert rows(jurisdiction_db) == (0, 0)


# --- adding a quote -----------------------------------------------------------------------------------------------------------


def test_the_first_quote_starts_the_decision_and_is_its_second_version(judge, template, jurisdiction_db, hearing):
    hearing_id, job = hearing
    tag = dictated_tag(template)

    response = quote(judge, hearing_id, job.id, "seg-1")

    assert response.status_code == 200, response.text
    document = response.json()
    assert (document["state"], document["version"]) == ("draft", 2)
    (added,) = document["quotes"]
    assert {k: v for k, v in added.items() if k != "id"} == {
        "recording_id": str(job.id),
        "day": "2026-12-18",
        "segment_id": "seg-1",
        "start_time": NOON,
        "speaker": "Witness",
        "text": SPEAKER_WORDS,
        "section_tag": tag,
        "unconfirmed_words": False,
        "segment_present": True,
    }
    assert texts(document, tag) == [*BASE, f"Witness said: “{SPEAKER_WORDS}”"]
    assert document["blocks"][tag]["state"] == "filled"
    assert response.headers["Cache-Control"] == "no-store"
    assert rows(jurisdiction_db) == (1, 2)
    assert is_durable(jurisdiction_db, hearing_id) is True
    first, second = versions(jurisdiction_db)
    assert (first.number, first.kind, second.number, second.kind) == (1, "started", 2, "quote")
    assert second.summary == [f"Quoted Witness at 13:49 under “{document['blocks'][tag]['label']}”"]
    row = stored_row(jurisdiction_db, hearing_id)
    (stored_quote,) = row.quotes
    assert set(stored_quote) == {
        "id",
        "recording_id",
        "day",
        "segment_id",
        "start_time",
        "speaker",
        "text",
        "section_tag",
        "unconfirmed_words",
        "added_at",
    }
    assert stored_quote["id"] == added["id"]
    assert get(judge, hearing_id).json() == document


def test_a_quote_on_a_stored_decision_is_a_version_and_a_read_writes_nothing(judge, jurisdiction_db, hearing):
    hearing_id, job = hearing
    assert put(judge, hearing_id).status_code == 201

    response = quote(judge, hearing_id, job.id, "seg-2")

    document = response.json()
    assert (document["state"], document["version"]) == ("draft", 2)
    assert rows(jurisdiction_db) == (1, 2)
    before = rows(jurisdiction_db)
    get(judge, hearing_id)
    get(judge, hearing_id)
    assert rows(jurisdiction_db) == before
    assert versions(jurisdiction_db)[-1].summary[0] == "Quoted Judge at 15:00 under “Judgment text”"


def test_the_time_in_the_line_is_minutes_and_seconds_like_the_transcript_page():
    assert [decisions.clock_of(s) for s in (0, 5.9, 829.0, 3723.2, -4)] == ["0:00", "0:05", "13:49", "62:03", "0:00"]


def test_a_repeat_of_the_same_passage_is_the_same_quote_and_writes_nothing(judge, jurisdiction_db, hearing):
    hearing_id, job = hearing
    first = quote(judge, hearing_id, job.id, "seg-1").json()
    count = rows(jurisdiction_db)
    revision = stored_row(jurisdiction_db, hearing_id).revision

    again = quote(judge, hearing_id, job.id, "seg-1")

    assert again.status_code == 200
    assert [q["id"] for q in again.json()["quotes"]] == [q["id"] for q in first["quotes"]]
    assert again.json() == first
    assert rows(jurisdiction_db) == count
    assert stored_row(jurisdiction_db, hearing_id).revision == revision


def test_quotes_are_in_the_order_quoted_and_each_is_its_own_paragraph(judge, template, jurisdiction_db, hearing):
    hearing_id, job = hearing
    tag = dictated_tag(template)

    quote(judge, hearing_id, job.id, "seg-3")
    document = quote(judge, hearing_id, job.id, "seg-1").json()

    assert [q["segment_id"] for q in document["quotes"]] == ["seg-3", "seg-1"]
    assert texts(document, tag) == [
        *BASE,
        "Witness said: “A third passage.”",
        f"Witness said: “{SPEAKER_WORDS}”",
    ]
    assert get(judge, hearing_id).json()["version"] == 3


def test_a_passage_of_a_two_day_hearing_carries_its_days_date_and_recording(judge, jurisdiction_db, et, hearing):
    hearing_id, first_day = hearing
    second_day = add_day(
        jurisdiction_db, et, hearing_id, [segment("d2-1", "Said on the second day.", 61.0)], day=date(2026, 12, 19)
    )

    one = quote(judge, hearing_id, second_day.id, "d2-1").json()["quotes"][0]
    other = quote(judge, hearing_id, first_day.id, "seg-1").json()["quotes"][1]

    assert (one["day"], one["recording_id"], one["start_time"]) == ("2026-12-19", str(second_day.id), 61.0)
    assert (other["day"], other["recording_id"]) == ("2026-12-18", str(first_day.id))
    # The same segment id in two days is two passages.
    set_entries(jurisdiction_db, second_day.id, [segment("seg-1", "Another seg-1.", 5.0)])
    assert quote(judge, hearing_id, second_day.id, "seg-1").json()["quotes"][-1]["text"] == "Another seg-1."


# --- the passage is read by the server ---------------------------------------------------------------------------------------


def test_the_words_are_the_corrected_words_and_a_later_correction_does_not_change_the_quote(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    set_entries(
        jurisdiction_db,
        job.id,
        [segment("seg-1", "The original words.", corrected_text="The corrected words."), segment("seg-2", "Other.")],
    )

    added = quote(judge, hearing_id, job.id, "seg-1").json()
    set_entries(
        jurisdiction_db,
        job.id,
        [segment("seg-1", "The original words.", corrected_text="Changed again."), segment("seg-2", "Other.")],
    )
    later = get(judge, hearing_id).json()

    assert added["quotes"][0]["text"] == "The corrected words."
    assert later["quotes"][0]["text"] == "The corrected words."
    assert texts(later, tag)[-1] == "Witness said: “The corrected words.”"
    assert later["quotes"][0]["segment_present"] is True


def test_the_words_of_a_word_correction_are_what_is_kept(judge, jurisdiction_db, hearing):
    hearing_id, job = hearing
    words = [
        {"text": "I", "start_time": 0.0, "end_time": 0.1, "confidence": 0.9},
        {"text": "was", "start_time": 0.1, "end_time": 0.2, "confidence": 0.9},
        {"text": "thare", "start_time": 0.2, "end_time": 0.3, "confidence": 0.4},
    ]
    set_entries(
        jurisdiction_db,
        job.id,
        [
            segment(
                "seg-1",
                "I was thare",
                words=words,
                word_corrections=[{"start_word_index": 2, "end_word_index": 2, "text": "there"}],
            )
        ],
    )

    added = quote(judge, hearing_id, job.id, "seg-1").json()["quotes"][0]

    assert added["text"] == "I was there"
    assert added["unconfirmed_words"] is False  # corrected: nothing left to check


def test_words_to_check_follow_the_transcript_pages_rule(judge, jurisdiction_db, hearing, monkeypatch):
    hearing_id, job = hearing
    set_entries(
        jurisdiction_db,
        job.id,
        [
            segment("low", "Low confidence.", 1.0, confidence=0.3),
            segment("edge", "Exactly the default.", 2.0, confidence=0.65),
            segment("high", "High confidence.", 3.0, confidence=0.95),
            segment("accepted", "Accepted as it is.", 4.0, confidence=0.3, accepted=True),
            segment("fixed", "Fixed.", 5.0, confidence=0.3, corrected_text="Fixed by a person."),
            segment("none", "No score.", 6.0, confidence=None),
        ],
    )

    flags = {
        sid: quote(judge, hearing_id, job.id, sid).json()["quotes"][-1]["unconfirmed_words"]
        for sid in ("low", "edge", "high", "accepted", "fixed", "none")
    }

    assert flags == {"low": True, "edge": False, "high": False, "accepted": False, "fixed": False, "none": False}

    # The configured cut-off is the one the transcript uses; an explicit 0.0 is honoured, not read as "unset".
    for configured, expected in (("0.0", False), ("0.99", True)):
        monkeypatch.setenv("LOW_CONFIDENCE_THRESHOLD", configured)
        settings_recording.get_settings.cache_clear()
        try:
            set_entries(
                jurisdiction_db,
                job.id,
                [segment("probe", "Probe.", 7.0, confidence=0.5 if configured == "0.0" else 0.95)],
            )
            assert quote(judge, hearing_id, job.id, "probe").json()["quotes"][-1]["unconfirmed_words"] is expected
        finally:
            monkeypatch.delenv("LOW_CONFIDENCE_THRESHOLD")
            settings_recording.get_settings.cache_clear()
        decision = stored_row(jurisdiction_db, hearing_id)
        probe = next(q for q in decision.quotes if q["segment_id"] == "probe")
        assert probe["unconfirmed_words"] is expected
        unquote(judge, hearing_id, probe["id"])


def test_a_speaker_with_no_name_is_called_unknown_speaker(judge, jurisdiction_db, hearing):
    hearing_id, job = hearing
    set_entries(jurisdiction_db, job.id, [segment("seg-1", "Nameless words.", speaker="  ")])

    added = quote(judge, hearing_id, job.id, "seg-1").json()["quotes"][0]

    assert added["speaker"] == "Unknown speaker"


def test_a_transcript_from_before_segment_ids_is_quoted_by_the_id_the_page_derives(judge, jurisdiction_db, hearing):
    """The live read gives an older transcript's passage the id derived from its content, the same on every read: that is the
    id the page sends and the one the server finds (BD-decision-8-2)."""
    hearing_id, job = hearing
    set_entries(jurisdiction_db, job.id, [segment(None, "An older passage.", 12.0), segment(None, "Another.", 20.0)])
    with Session(jurisdiction_db) as session:
        derived = [
            e.id
            for e in transcript_entries.to_dialogue_entries(session.get(SpeechBatchJob, job.id), announcements=False)
        ]
    assert all(i and i.startswith("seg_") for i in derived)

    added = quote(judge, hearing_id, job.id, derived[0])

    assert added.status_code == 200, added.text
    assert added.json()["quotes"][0]["text"] == "An older passage."
    assert get(judge, hearing_id).json()["quotes"][0]["segment_present"] is True


def test_a_wrong_recording_or_passage_is_404_and_nothing_is_stored(judge, jurisdiction_db, et, template, hearing):
    hearing_id, job = hearing
    elsewhere = make_hearing(jurisdiction_db, et, template)
    other_job = add_day(jurisdiction_db, et, elsewhere, [segment("seg-1", "Another hearing's words.")])
    legacy = add_job(
        jurisdiction_db,
        user_id=judge_user(jurisdiction_db).id,
        jurisdiction_id=et.id,
        status=JobStatus.SUCCEEDED,
        dialogue_entries=[segment("seg-1", "Not in any hearing.")],
    )

    for job_id in (other_job.id, uuid4(), legacy.id):
        assert code_of(quote(judge, hearing_id, job_id, "seg-1")) == (404, "job_not_found")
    for segment_id in ("seg-9", "SEG-1", "seg-1 "):
        assert code_of(quote(judge, hearing_id, job.id, segment_id)) == (404, "segment_not_found")
    assert rows(jurisdiction_db) == (0, 0)


def test_nothing_is_quoted_in_a_jurisdiction_that_does_not_use_hearing_recordings(
    judge, jurisdiction_db, template, hearing
):
    """The recording area is not there for it (404), so its words are not copied into a decision either."""
    hearing_id, job = hearing
    with Session(jurisdiction_db) as session:
        row = session.exec(select(Jurisdiction).where(Jurisdiction.code == "ET")).one()
        row.settings = {"features": {"hearing_recordings": False}}
        session.add(row)
        session.commit()

    response = quote(judge, hearing_id, job.id, "seg-1")

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "job_not_found"), response.text
    assert "SECRETSPEECH" not in response.text
    assert rows(jurisdiction_db) == (0, 0)


def test_another_judges_recording_is_not_quotable_in_my_hearing(judge, jurisdiction_db, et, hearing):
    from tests.unit.jurisdiction_fixtures import add_member, add_user

    hearing_id, _job = hearing
    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    foreign = add_job(
        jurisdiction_db,
        user_id=other.id,
        jurisdiction_id=et.id,
        status=JobStatus.SUCCEEDED,
        dialogue_entries=[segment("seg-1", "Their words.")],
    )

    assert code_of(quote(judge, hearing_id, foreign.id, "seg-1")) == (404, "job_not_found")
    assert rows(jurisdiction_db) == (0, 0)


def test_a_recording_with_no_transcript_yet_has_no_passage_to_quote(judge, jurisdiction_db, et, hearing):
    hearing_id, _job = hearing
    pending = add_job(
        jurisdiction_db,
        hearing_id=hearing_id,
        user_id=judge_user(jurisdiction_db).id,
        jurisdiction_id=et.id,
        status=JobStatus.PENDING,
    )

    assert code_of(quote(judge, hearing_id, pending.id, "seg-1")) == (404, "segment_not_found")


def test_an_announcement_is_422_not_speech_when_announcements_are_recognised(
    judge, jurisdiction_db, hearing, monkeypatch
):
    hearing_id, job = hearing
    set_entries(
        jurisdiction_db,
        job.id,
        [
            segment("ann", "This call is being recorded.", 1.0, kind="announcement", repeat_count=1),
            segment("seg-1", "Speech."),
        ],
    )
    monkeypatch.setenv("TRANSCRIPT_ANNOUNCEMENTS", "true")
    settings_dictation.get_settings.cache_clear()
    feature_flags.invalidate_cache()
    try:
        refused = quote(judge, hearing_id, job.id, "ann")
        assert code_of(refused) == (422, "not_speech")
        assert rows(jurisdiction_db) == (0, 0)
        assert quote(judge, hearing_id, job.id, "seg-1").status_code == 200
    finally:
        monkeypatch.delenv("TRANSCRIPT_ANNOUNCEMENTS")
        settings_dictation.get_settings.cache_clear()
        feature_flags.invalidate_cache()
    # With recognition off the page shows the passage as speech, so it can be quoted.
    assert quote(judge, hearing_id, job.id, "ann").status_code == 200


# --- where it goes: the template's quote target (DA-15) ----------------------------------------------------------------


def test_the_quote_goes_under_the_box_labelled_evidence_in_any_case(judge, jurisdiction_db, et, sections):
    template = sections(evidence="eViDeNcE")
    hearing_id, job = sections_hearing(jurisdiction_db, et, template, said=None)

    document = quote(judge, hearing_id, job.id, "seg-1").json()

    assert document["quotes"][0]["section_tag"] == "Findings"
    assert texts(document, "Findings")[-1] == "Witness said: “Evidence words.”"
    # The box has no dictated words, so it is still a gap, with the quote under its marker: a quote is not dictation.
    assert document["blocks"]["Findings"]["state"] == "empty_dictated"
    assert "Findings" in [g["tag"] for g in document["gaps"]]
    assert texts(document, "Findings")[0] == "[eViDeNcE: nothing dictated yet]"
    assert texts(document, "Background")[-1] != "Witness said: “Evidence words.”"


def test_the_box_labelled_the_evidence_gets_the_quote_too(judge, jurisdiction_db, et, sections):
    """The prototype's own template labels its Evidence box "The evidence"."""
    template = sections(evidence="The evidence")
    hearing_id, job = sections_hearing(jurisdiction_db, et, template)

    document = quote(judge, hearing_id, job.id, "seg-1").json()

    assert document["quotes"][0]["section_tag"] == "Findings"
    assert texts(document, "Findings")[-1] == "Witness said: “Evidence words.”"
    assert texts(document, "Background")[-1] != "Witness said: “Evidence words.”"


def test_with_no_evidence_box_it_goes_under_the_first_dictated_box_and_the_block_says_which(
    judge, jurisdiction_db, et, sections
):
    template = sections()
    hearing_id, job = sections_hearing(jurisdiction_db, et, template)

    document = quote(judge, hearing_id, job.id, "seg-1").json()

    assert document["quotes"][0]["section_tag"] == "Background"
    assert texts(document, "Background")[-1] == "Witness said: “Evidence words.”"
    assert document["blocks"][document["quotes"][0]["section_tag"]]["label"] == "Background"


def test_a_template_with_nowhere_to_put_a_quote_is_409_no_quote_target(judge, jurisdiction_db, hearing, monkeypatch):
    """The admin's save refuses a template with no dictated box, so a hearing's template always has one; the refusal is still
    the answer if it has none (a template made before that rule), and nothing is stored."""
    hearing_id, job = hearing
    monkeypatch.setattr(decision_preview, "quote_target", lambda fields: None)

    refused = quote(judge, hearing_id, job.id, "seg-1")

    assert code_of(refused) == (409, "no_quote_target")
    assert rows(jurisdiction_db) == (0, 0)


def test_a_hearing_with_no_template_is_409_no_quote_target(judge, jurisdiction_db, et, template):
    hearing_id = make_hearing(jurisdiction_db, et, template, pinned=False)
    job = add_day(jurisdiction_db, et, hearing_id, [segment("seg-1", "Words.")])

    refused = quote(judge, hearing_id, job.id, "seg-1")

    assert code_of(refused) == (409, "no_quote_target")
    assert rows(jurisdiction_db) == (0, 0)


def test_the_target_rule_and_the_placement_without_a_database():
    def field(tag: str, label: str, kind: str = "dictated") -> t.TemplateField:
        return t.TemplateField(tag=tag, label=label, type=kind, required=False)

    fields = [field("A", "Intro"), field("B", "Facts", "text"), field("C", " EVIDENCE "), field("D", "Reasons")]
    assert decision_preview.quote_target(fields).tag == "C"
    assert decision_preview.quote_target([field("A", "Intro"), field("D", "Reasons")]).tag == "A"
    assert decision_preview.quote_target([field("B", "Facts", "text")]) is None
    assert decision_preview.quote_target([]) is None

    # The box whose tag is Evidence wins whatever its label is (the prototype picks it by tag, its label is "The evidence").
    assert decision_preview.quote_target([field("A", "Intro"), field("Evidence", "The evidence")]).tag == "Evidence"
    assert decision_preview.quote_target([field("A", "Intro"), field("evidence", "Findings")]).tag == "evidence"
    # ... and wins over another box that is labelled Evidence.
    tagged_and_labelled = [field("A", "Evidence"), field("Evidence", "Findings"), field("C", "The evidence")]
    assert decision_preview.quote_target(tagged_and_labelled).tag == "Evidence"
    # A label "Evidence" or "The evidence" comes next, the first of them; the rule is unchanged for anything else.
    assert (
        decision_preview.quote_target([field("A", "Intro"), field("B", "The Evidence"), field("C", "Evidence")]).tag
        == "B"
    )
    assert decision_preview.quote_target([field("A", "Intro"), field("B", "Evidence of loss")]).tag == "A"
    # A box that is not dictated is never the target, whatever it is called.
    assert decision_preview.quote_target([field("Evidence", "The evidence", "text"), field("A", "Intro")]).tag == "A"

    # A quote whose box is gone from the template prints under the box a new quote would go under.
    moved = Quote(id="q", recording_id="r", segment_id="s", start_time=1, speaker="W", text="t", section_tag="Gone")
    kept = Quote(id="k", recording_id="r", segment_id="s2", start_time=2, speaker="W", text="u", section_tag="A")
    placed = decision_preview._placed([moved, kept], fields)
    assert {tag: [q.id for q in found] for tag, found in placed.items()} == {"C": ["q"], "A": ["k"]}
    assert decision_preview._placed([moved], [field("B", "Facts", "text")]) == {}
    assert decision_preview.quote_text(kept) == "W said: “u”"


# --- the status (DA-13) -------------------------------------------------------------------------------------------------------


def test_a_quote_takes_a_ready_decision_back_to_draft_and_so_does_taking_it_out(
    judge, jurisdiction_db, complete_hearing, et
):
    job = add_day(jurisdiction_db, et, complete_hearing, [segment("seg-1", "Words.")])
    assert status(judge, complete_hearing, "ready", 1).json()["state"] == "ready"

    added = quote(judge, complete_hearing, job.id, "seg-1")

    assert added.json()["state"] == "draft"
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.ready_hash) == ("draft", None)
    ready = status(judge, complete_hearing, "ready", added.json()["version"])
    assert ready.json()["state"] == "ready"

    removed = unquote(judge, complete_hearing, added.json()["quotes"][0]["id"])

    assert removed.json()["state"] == "draft"
    row = stored_row(jurisdiction_db, complete_hearing)
    assert (row.status, row.ready_hash) == ("draft", None)


def test_an_issued_decision_refuses_to_add_or_remove_a_quote_and_repeats_are_refused_too(
    judge, jurisdiction_db, et, complete_hearing
):
    job = add_day(jurisdiction_db, et, complete_hearing, [segment("seg-1", "Words."), segment("seg-2", "More.")])
    quoted = quote(judge, complete_hearing, job.id, "seg-1").json()
    assert status(judge, complete_hearing, "ready", quoted["version"]).status_code == 200
    issued = status(judge, complete_hearing, "issued", quoted["version"] + 1).json()
    count, last = rows(jurisdiction_db), stored_row(jurisdiction_db, complete_hearing).revision

    attempts = [
        quote(judge, complete_hearing, job.id, "seg-2"),
        quote(judge, complete_hearing, job.id, "seg-1"),  # already quoted: still a write to an issued decision
        unquote(judge, complete_hearing, quoted["quotes"][0]["id"]),
        unquote(judge, complete_hearing, "not-a-quote"),
    ]

    for refused in attempts:
        assert code_of(refused) == (409, "decision_issued")
    assert rows(jurisdiction_db) == count
    assert stored_row(jurisdiction_db, complete_hearing).revision == last
    again = get(judge, complete_hearing).json()
    assert (again["state"], [q["id"] for q in again["quotes"]]) == ("issued", [q["id"] for q in issued["quotes"]])


# --- taking a quote out ------------------------------------------------------------------------------------------------------


def test_taking_a_quote_out_removes_its_paragraph_and_is_written_into_the_working_version(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    first = quote(judge, hearing_id, job.id, "seg-1").json()
    both = quote(judge, hearing_id, job.id, "seg-2").json()
    gone = both["quotes"][0]["id"]

    removed = unquote(judge, hearing_id, gone)

    assert removed.status_code == 200, removed.text
    document = removed.json()
    assert [q["segment_id"] for q in document["quotes"]] == ["seg-2"]
    assert texts(document, tag) == [*BASE, "Judge said: “I left at six.”"]
    assert document["version"] == both["version"] + 1
    # the quotes and their removal are one working version (the first quote started the decision), its lines in order
    assert [(v.number, v.kind) for v in versions(jurisdiction_db)] == [(1, "started"), (2, "quote")]
    assert versions(jurisdiction_db)[-1].summary == [
        "Quoted Witness at 13:49 under “Judgment text”",
        "Quoted Judge at 15:00 under “Judgment text”",
        "Removed the quote at 13:49",
    ]
    assert [q["id"] for q in stored_row(jurisdiction_db, hearing_id).quotes] == [both["quotes"][1]["id"]]
    assert first["quotes"][0]["id"] == gone


def test_taking_out_the_only_quote_leaves_the_box_as_it_was(judge, template, jurisdiction_db, hearing):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    before = get(judge, hearing_id).json()
    added = quote(judge, hearing_id, job.id, "seg-1").json()

    removed = unquote(judge, hearing_id, added["quotes"][0]["id"]).json()

    assert removed["quotes"] == []
    assert texts(removed, tag) == texts(before, tag)
    assert stored_row(jurisdiction_db, hearing_id).quotes == []


def test_an_unknown_quote_is_404_and_so_is_any_quote_when_nothing_is_stored(judge, jurisdiction_db, hearing):
    hearing_id, job = hearing

    assert code_of(unquote(judge, hearing_id, "q1")) == (404, "quote_not_found")
    assert rows(jurisdiction_db) == (0, 0)
    quote(judge, hearing_id, job.id, "seg-1")
    count = rows(jurisdiction_db)

    assert code_of(unquote(judge, hearing_id, "q1")) == (404, "quote_not_found")
    assert rows(jurisdiction_db) == count


# --- a quote and the judge's edit of its box ---------------------------------------------------------------------------------


def test_saving_the_box_with_its_quote_in_the_text_keeps_one_copy_and_removing_the_quote_removes_its_paragraph(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    quoted = quote(judge, hearing_id, job.id, "seg-1").json()
    quote_paragraph = f"Witness said: “{SPEAKER_WORDS}”"

    saved = edit(judge, hearing_id, tag, ["The claim succeeds in part.", quote_paragraph], quoted["version"])

    assert saved.status_code == 200, saved.text
    document = saved.json()
    assert texts(document, tag) == ["The claim succeeds in part.", quote_paragraph]  # not printed twice
    assert document["blocks"][tag]["edited"] is True
    assert stored_row(jurisdiction_db, hearing_id).edits[tag]["quotes_inline"] == [quoted["quotes"][0]["id"]]
    assert get(judge, hearing_id).json() == document

    create(judge, hearing_id)  # the removal is then a version of its own, so its lines are its alone
    removed = unquote(judge, hearing_id, quoted["quotes"][0]["id"])

    assert texts(removed.json(), tag) == ["The claim succeeds in part."]
    row = stored_row(jurisdiction_db, hearing_id)
    assert "quotes_inline" not in row.edits[tag]
    assert [p["text"] for p in row.edits[tag]["paragraphs"]] == ["The claim succeeds in part."]
    assert versions(jurisdiction_db)[-1].summary == ["Removed the quote at 13:49"]  # no "Edited" line besides it

    # A later save into the same working version makes the comparison again: the line stays out.
    other = edit(judge, hearing_id, "Jurisdiction", ["ET (Employment Tribunals)"], removed.json()["version"])
    assert other.status_code == 200, other.text
    label = other.json()["blocks"]["Jurisdiction"]["label"]
    assert versions(jurisdiction_db)[-1].summary == ["Removed the quote at 13:49", f"Edited “{label}”"]


def test_a_quote_paragraph_the_judge_has_changed_is_theirs_and_stays_when_the_quote_is_taken_out(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    quoted = quote(judge, hearing_id, job.id, "seg-1").json()
    reworded = "Witness said: “the appellant was at home”"
    saved = edit(judge, hearing_id, tag, ["The claim succeeds.", reworded], quoted["version"]).json()

    assert texts(saved, tag) == ["The claim succeeds.", reworded]
    removed = unquote(judge, hearing_id, quoted["quotes"][0]["id"]).json()

    assert removed["quotes"] == []
    assert texts(removed, tag) == ["The claim succeeds.", reworded]  # the judge's own words are never dropped silently


def test_a_quote_added_after_the_box_was_edited_prints_below_the_edit_and_a_reset_brings_the_quotes_back_under_the_source(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    first = quote(judge, hearing_id, job.id, "seg-1").json()
    saved = edit(judge, hearing_id, tag, ["Mine.", f"Witness said: “{SPEAKER_WORDS}”"], first["version"]).json()

    second = quote(judge, hearing_id, job.id, "seg-2").json()

    assert texts(second, tag) == ["Mine.", f"Witness said: “{SPEAKER_WORDS}”", "Judge said: “I left at six.”"]
    again = edit(judge, hearing_id, tag, texts(second, tag), second["version"])
    assert again.status_code == 200
    assert versions(jurisdiction_db)[-1].kind == "quote"  # saving the same words wrote no version

    reset = judge.delete(f"/api/decisions/{hearing_id}/blocks/{tag}/edit?version={second['version']}").json()

    assert texts(reset, tag) == [
        *BASE,
        f"Witness said: “{SPEAKER_WORDS}”",
        "Judge said: “I left at six.”",
    ]
    assert reset["blocks"][tag]["edited"] is False
    assert saved["blocks"][tag]["edited"] is True


def test_saving_the_source_words_with_the_quotes_under_them_is_not_an_edit(judge, template, jurisdiction_db, hearing):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    first = quote(judge, hearing_id, job.id, "seg-1").json()
    changed = edit(judge, hearing_id, tag, ["Different.", f"Witness said: “{SPEAKER_WORDS}”"], first["version"]).json()

    back = edit(judge, hearing_id, tag, [*BASE, f"Witness said: “{SPEAKER_WORDS}”"], changed["version"])

    assert back.status_code == 200, back.text
    assert back.json()["blocks"][tag]["edited"] is False
    assert stored_row(jurisdiction_db, hearing_id).edits == {}
    assert texts(back.json(), tag) == [*BASE, f"Witness said: “{SPEAKER_WORDS}”"]


def test_a_box_with_only_a_quote_and_no_dictation_can_be_saved_without_the_marker(judge, jurisdiction_db, et, sections):
    template = sections()
    hearing_id, job = sections_hearing(jurisdiction_db, et, template, said=None)
    quoted = quote(judge, hearing_id, job.id, "seg-1").json()
    paragraph = "Witness said: “Evidence words.”"
    assert texts(quoted, "Background") == ["[Background: nothing dictated yet]", paragraph]

    unchanged = edit(
        judge, hearing_id, "Background", ["[Background: nothing dictated yet]", paragraph], quoted["version"]
    )

    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["version"] == quoted["version"]  # nothing changed: nothing written
    saved = edit(judge, hearing_id, "Background", ["The judge's words.", paragraph], quoted["version"]).json()
    assert saved["blocks"]["Background"]["state"] == "filled"
    assert texts(saved, "Background") == ["The judge's words.", paragraph]
    assert "Background" not in [g["tag"] for g in saved["gaps"]]


def test_removing_the_quote_that_was_all_that_was_left_of_the_edit_ends_the_edit(
    judge, template, jurisdiction_db, hearing
):
    """The judge deleted the box's own words and kept only the quote; with the quote taken out nothing is left of the edit, so
    the box follows its sources again rather than staying empty and "edited"."""
    hearing_id, job = hearing
    tag = dictated_tag(template)
    quoted = quote(judge, hearing_id, job.id, "seg-1").json()
    quote_paragraph = f"Witness said: “{SPEAKER_WORDS}”"
    saved = edit(judge, hearing_id, tag, [quote_paragraph], quoted["version"])
    assert saved.status_code == 200, saved.text
    assert texts(saved.json(), tag) == [quote_paragraph]

    removed = unquote(judge, hearing_id, quoted["quotes"][0]["id"])

    assert removed.status_code == 200, removed.text
    assert removed.json()["quotes"] == []
    assert texts(removed.json(), tag) == BASE
    assert removed.json()["blocks"][tag]["edited"] is False
    assert stored_row(jurisdiction_db, hearing_id).edits == {}


# --- two requests for the same passage at once --------------------------------------------------------------------------------


def _lose_the_race(monkeypatch, document: dict) -> None:
    def lose(*args, **kwargs):
        raise decisions.Refused(
            409,
            decisions.DECISION_CHANGED,
            "This decision changed.",
            document=DecisionDocument.model_validate(document),
        )

    monkeypatch.setattr(decisions, "_write_version", lose)


def test_a_request_that_loses_the_race_for_the_same_passage_is_answered_as_a_repeat(
    judge, jurisdiction_db, hearing, monkeypatch
):
    hearing_id, job = hearing
    first = quote(judge, hearing_id, job.id, "seg-3").json()
    count = rows(jurisdiction_db)
    # What the winner of the race left: the document with the quote of seg-1 in it.
    winner = json.loads(json.dumps(first))
    winner["quotes"].append({**first["quotes"][0], "id": str(uuid4()), "segment_id": "seg-1"})
    _lose_the_race(monkeypatch, winner)

    response = quote(judge, hearing_id, job.id, "seg-1")

    assert response.status_code == 200, response.text
    assert [q["segment_id"] for q in response.json()["quotes"]] == ["seg-3", "seg-1"]
    assert rows(jurisdiction_db) == count
    assert [q["segment_id"] for q in stored_row(jurisdiction_db, hearing_id).quotes] == [
        "seg-3"
    ]  # ours was not added twice


def test_a_decision_changed_that_does_not_hold_the_passage_is_still_409(judge, jurisdiction_db, hearing, monkeypatch):
    hearing_id, job = hearing
    first = quote(judge, hearing_id, job.id, "seg-3").json()
    _lose_the_race(monkeypatch, first)  # the other change did not quote seg-1

    assert code_of(quote(judge, hearing_id, job.id, "seg-1")) == (409, "decision_changed")


# --- the segment later merged -------------------------------------------------------------------------------------------------


def test_a_quote_keeps_its_words_and_time_when_its_passage_is_merged_away_and_says_so(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    added = quote(judge, hearing_id, job.id, "seg-1").json()
    assert added["quotes"][0]["segment_present"] is True

    set_entries(
        jurisdiction_db,
        job.id,
        [segment("merged-1", f"{SPEAKER_WORDS} and more.", NOON), segment("seg-3", "A third passage.", 1000.0)],
    )
    after = get(judge, hearing_id).json()

    (kept,) = after["quotes"]
    assert (kept["segment_present"], kept["start_time"], kept["text"]) == (False, NOON, SPEAKER_WORDS)
    assert texts(after, tag)[-1] == f"Witness said: “{SPEAKER_WORDS}”"
    assert stored_row(jurisdiction_db, hearing_id).quotes[0]["segment_id"] == "seg-1"  # presence is read, never stored
    assert "segment_present" not in stored_row(jurisdiction_db, hearing_id).quotes[0]
    # And a recording that is no longer part of the hearing is the same: the client seeks by time.
    with Session(jurisdiction_db) as session:
        session.delete(session.get(SpeechBatchJob, job.id))
        session.commit()
    assert get(judge, hearing_id).json()["quotes"][0]["segment_present"] is False


# --- the Word file and the page ------------------------------------------------------------------------------------------------


def test_the_word_file_prints_the_attribution_and_the_words_and_not_the_time(
    judge, template, jurisdiction_db, hearing, tmp_path, monkeypatch
):
    from tests.unit.template_docx import document_text

    monkeypatch.setattr(routes_decision, "_DECISION_DOCUMENTS_DIR", tmp_path / "out")
    hearing_id, job = hearing
    quote(judge, hearing_id, job.id, "seg-1")

    response = get(judge, hearing_id, "/document")

    assert response.status_code == 200, response.text
    lines = document_text(response.content)
    assert any(f"Witness said: “{SPEAKER_WORDS}”" in line for line in lines)
    assert not any("13:49" in line for line in lines)


def test_a_quote_changes_the_content_hash_so_a_ready_mark_does_not_survive_it(judge, jurisdiction_db, hearing):
    hearing_id, job = hearing
    put(judge, hearing_id)
    ready = status(judge, hearing_id, "ready", 1).json()
    assert ready["state"] == "ready"

    drafted = quote(judge, hearing_id, job.id, "seg-1").json()

    assert drafted["state"] == "draft"
    assert get(judge, hearing_id).json()["state"] == "draft"


# --- the versions list and restore (decision-7) ---------------------------------------------------------------------------------


def test_restoring_a_version_puts_its_quotes_and_the_edit_that_holds_them_back_together(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    first = quote(judge, hearing_id, job.id, "seg-1").json()  # version 2
    create(judge, hearing_id)
    paragraph = f"Witness said: “{SPEAKER_WORDS}”"
    edited = edit(judge, hearing_id, tag, ["Mine.", paragraph], first["version"]).json()  # version 3
    create(judge, hearing_id)
    gone = unquote(judge, hearing_id, first["quotes"][0]["id"]).json()  # version 4
    assert (gone["quotes"], texts(gone, tag)) == ([], ["Mine."])

    restored = judge.post(
        f"/api/decisions/{hearing_id}/versions/3/restore",
        content=json.dumps({"version": gone["version"]}),
        headers=OCTET,
    )

    assert restored.status_code == 200, restored.text
    document = restored.json()
    assert [q["segment_id"] for q in document["quotes"]] == ["seg-1"]
    assert texts(document, tag) == ["Mine.", paragraph]  # one copy: the edit holds it, so it is not printed again
    assert edited["version"] == 3


# --- the template moved ---------------------------------------------------------------------------------------------------------


def test_a_quote_after_the_template_moved_moves_the_pin_and_is_409_and_the_retry_is_the_quote(
    judge, template, jurisdiction_db, as_admin, et, complete_hearing
):
    job = add_day(jurisdiction_db, et, complete_hearing, [segment("seg-1", "Words.")])
    _original, new = status_tests._hearing_on_a_new_template_version(
        judge, template, jurisdiction_db, as_admin, complete_hearing
    )

    refused = quote(judge, complete_hearing, job.id, "seg-1")

    assert code_of(refused) == (409, "decision_changed")
    document = refused.json()["detail"]["document"]
    assert (document["template"]["revision"], document["quotes"]) == (new, [])
    assert stored_row(jurisdiction_db, complete_hearing).quotes == []

    kept = quote(judge, complete_hearing, job.id, "seg-1")

    assert kept.status_code == 200, kept.text
    assert kept.json()["template"]["revision"] == new
    assert len(kept.json()["quotes"]) == 1


# --- who and what ---------------------------------------------------------------------------------------------------------------


def test_another_judges_hearing_is_404_for_both_routes_and_nothing_is_written(judge, jurisdiction_db, et, hearing):
    from tests.unit.jurisdiction_fixtures import add_member, add_user, client_as

    hearing_id, job = hearing
    other = add_user(jurisdiction_db, "someone-else@example.test")
    add_member(jurisdiction_db, other, et)
    stranger = client_as(judge.app, jurisdiction_db, other)
    stranger.headers["X-Jurisdiction"] = "ET"

    for response in (quote(stranger, hearing_id, job.id, "seg-1"), unquote(stranger, hearing_id, "q1")):
        assert code_of(response) == (404, "hearing_not_found")
    assert rows(jurisdiction_db) == (0, 0)


def test_nothing_a_speaker_said_is_in_the_logs_or_the_audit_rows(judge, jurisdiction_db, hearing, caplog):
    hearing_id, job = hearing
    caplog.set_level(logging.DEBUG)

    added = quote(judge, hearing_id, job.id, "seg-1").json()
    quote(judge, hearing_id, job.id, "seg-1")
    unquote(judge, hearing_id, added["quotes"][0]["id"])
    quote(judge, hearing_id, job.id, "seg-9")  # refused

    assert "SECRETSPEECH" not in caplog.text
    audit = _all_audit(jurisdiction_db)
    assert decision_audit(jurisdiction_db) == []  # D40 lists export, issue, reopen and restore: not a quote
    assert "SECRETSPEECH" not in json.dumps([getattr(row, "detail", None) for row in audit], default=str)
    # The version lines say who, when and where, never what was said.
    lines = [line for v in versions(jurisdiction_db) for line in v.summary]
    assert "SECRETSPEECH" not in " ".join(lines)
    assert any(line.startswith("Quoted Witness at 13:49 under") for line in lines)


def test_a_quote_and_the_edits_around_it_are_written_into_one_working_version(
    judge, template, jurisdiction_db, hearing
):
    hearing_id, job = hearing
    tag = dictated_tag(template)
    first = edit(judge, hearing_id, tag, ["Mine."], None).json()
    quoted = quote(judge, hearing_id, job.id, "seg-1").json()
    after = edit(judge, hearing_id, tag, ["Mine, again.", f"Witness said: “{SPEAKER_WORDS}”"], quoted["version"]).json()

    kinds = [v.kind for v in versions(jurisdiction_db)]

    assert kinds == ["started", "edit"]
    assert (first["version"], quoted["version"], after["version"]) == (2, 3, 4)
    version: HearingDecisionVersion = versions(jurisdiction_db)[1]
    assert any(line.startswith("Quoted Witness") for line in version.summary)
    assert version.snapshot["edits"][tag]["paragraphs"][0]["text"] == "Mine, again."

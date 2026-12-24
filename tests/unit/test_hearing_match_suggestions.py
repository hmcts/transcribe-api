"""DIAAT-554 part e (D5, S-2.8): match suggestions by normalised case reference.

``POST /api/hearing-records/matches`` with ``{case_reference, exclude_hearing}`` as an ``application/octet-stream``
JSON body (never a query string, so a reference is not in Front Door or access logs) through the real application on SQLite: the
caller's own hearings in the active jurisdiction whose case reference equals the typed one once both are normalised
(trimmed, case-folded, spacing and punctuation ignored), newest first, at most ten, each with its day count, day dates,
recording state and whether it has a dictation. It only suggests: nothing is written, audited or merged. Another judge's
hearing and another jurisdiction's are never returned.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.blob_stores import install_memory_blob_storage
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.domain import audit, audit_recording, hearings
from transcribe_api.domain.auth import dependencies_dictation, dependencies_recording
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser as DictationUser
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser as RecordingUser
from transcribe_api.domain.models_dictation import AuditLog, Transcription
from transcribe_api.domain.models_recording import Hearing, HearingWorkspace, JobStatus, SpeechBatchJob, User
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.db_recording import get_session

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-0000000000c3")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
URL = "/api/hearing-records/matches"


# --- the application, a database and what is in it ---------------------------------------------------------------


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "hearing-matches.db")
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def records_on(monkeypatch):
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "true")
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


@pytest.fixture
def app(engine, monkeypatch):
    from transcribe_api.api import routes_hearing_records
    from transcribe_api.api.app import create_app
    from transcribe_api.api.routes_recording import limiter
    from transcribe_api.runtime import db_connection

    install_memory_blob_storage(monkeypatch)
    limiter.reset()
    monkeypatch.setattr(audit, "get_engine", lambda: engine)
    monkeypatch.setattr(audit_recording, "_insert", lambda rows: None)
    monkeypatch.setattr(routes_hearing_records, "get_engine", lambda: engine)
    monkeypatch.setattr(db_connection, "get_engine", lambda: engine)

    def session():
        with Session(engine) as s:
            yield s

    application = create_app()
    application.dependency_overrides[get_session] = session
    _act_as(application)
    return application


def _act_as(application, role: str = "Judge") -> None:
    db_user = User(id=USER_ID, azure_user_id=f"oid-{USER_ID}", email="judge@example.test", role=role, name="Ivy Judge")
    ctx = Context("IAC", role)
    application.dependency_overrides[dependencies_dictation.get_current_user] = lambda: DictationUser(
        db_user=db_user, ctx=ctx
    )
    application.dependency_overrides[dependencies_recording.get_current_user] = lambda: RecordingUser(
        db_user=db_user, ctx=ctx
    )


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _hearing(
    engine,
    reference: str | None = "PA/01234/2026",
    *,
    key: str | None | bool = True,
    user_id: UUID = USER_ID,
    jurisdiction_id: UUID = IAC_JURISDICTION_ID,
    created: datetime = T0,
    **columns,
) -> UUID:
    """A hearing. ``key`` True stores the normalised key of ``reference`` (as a hearing made since 0028 has), None leaves
    it unset (a hearing not backfilled yet), a string stores that."""
    if key is True:
        key = hearings.normalise_reference(reference)
    hearing = Hearing(
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_={"case_reference": reference} if reference is not None else {},
        reference_key=key or None,
        created_datetime=created,
        updated_datetime=created,
        last_activity_at=created,
        **columns,
    )
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _day(
    engine, hearing_id: UUID | None, on: date | None = None, status=JobStatus.SUCCEEDED, **fields
) -> SpeechBatchJob:
    fields.setdefault("jurisdiction_id", IAC_JURISDICTION_ID)
    return add_job(engine, hearing_id=hearing_id, hearing_date=on, status=status, **fields)


def _dictation(engine, hearing_id: UUID, *, user_id: UUID = USER_ID) -> UUID:
    row = Transcription(
        user_id=user_id,
        jurisdiction_id=IAC_JURISDICTION_ID,
        title="Decision: PA/01234/2026",
        hearing_id=hearing_id,
        created_datetime=T0,
        updated_datetime=T0,
    )
    with Session(engine) as session:
        session.add(row)
        session.commit()
        return row.id


OCTET_STREAM = {"Content-Type": "application/octet-stream"}


def _post(client, reference: str, **fields):
    """The search as the web sends it: JSON bytes as ``application/octet-stream``."""
    return client.post(URL, content=json.dumps({"case_reference": reference, **fields}).encode(), headers=OCTET_STREAM)


def _ask(client, reference: str, **fields) -> list[dict]:
    response = _post(client, reference, **fields)
    assert response.status_code == 200, response.text
    return response.json()


def _ids(found: list[dict]) -> list[str]:
    return [item["hearing_id"] for item in found]


def _everything(engine) -> dict:
    """Every table a suggestion could write to, for 'nothing was written'."""
    with Session(engine) as session:
        return {
            "hearings": sorted(
                (str(h.id), h.reference_key, h.durable, h.updated_datetime, h.last_activity_at, str(h.metadata_))
                for h in session.exec(select(Hearing)).all()
            ),
            "jobs": sorted(
                (str(j.id), str(j.hearing_id), j.hearing_date, j.updated_datetime)
                for j in session.exec(select(SpeechBatchJob)).all()
            ),
            "dictations": sorted(
                (str(t.id), str(t.hearing_id), t.reference_key, t.updated_datetime)
                for t in session.exec(select(Transcription)).all()
            ),
            "workspaces": [str(w.hearing_id) for w in session.exec(select(HearingWorkspace)).all()],
            "audit": len(session.exec(select(AuditLog)).all()),
        }


# --- what matches (D5) -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed", ["PA/01234/2026", "pa 01234 2026", "PA_01234_2026", "  Pa-01234.2026  ", "PA／01234／2026"]
)
def test_a_reference_equal_after_normalising_matches(client, engine, typed):
    hearing_id = _hearing(engine)

    assert _ids(_ask(client, typed)) == [str(hearing_id)]


def test_a_stored_reference_in_another_spelling_matches_too(client, engine):
    """The stored key is what is compared, so the hearing's own spelling does not matter."""
    hearing_id = _hearing(engine, "pa 01234 2026")

    assert _ids(_ask(client, "PA/01234/2026")) == [str(hearing_id)]


def test_unequal_digits_do_not_match(client, engine):
    _hearing(engine, "PA/01234/2026")

    assert _ask(client, "PA/01235/2026") == []
    assert _ask(client, "PA/01234/2025") == []
    assert _ask(client, "PA/0123/2026") == []


def test_a_longer_or_shorter_reference_is_not_a_prefix_match(client, engine):
    _hearing(engine, "PA/01234/2026")

    assert _ask(client, "PA/01234") == []
    assert _ask(client, "PA/01234/2026/1") == []


def test_the_answer_says_what_a_judge_needs_to_choose(client, engine):
    hearing_id = _hearing(engine, "PA/01234/2026")
    _day(engine, hearing_id, date(2026, 11, 3))
    _day(engine, hearing_id, date(2026, 11, 2))

    [match] = _ask(client, "pa 01234 2026")

    assert set(match) == {
        "hearing_id",
        "case_reference",
        "day_count",
        "day_dates",
        "recording_state",
        "has_dictation",
        "created_at",
    }
    assert match["hearing_id"] == str(hearing_id)
    assert match["case_reference"] == "PA/01234/2026"  # as the judge sees it, not the key
    assert match["day_count"] == 2
    assert match["day_dates"] == ["2026-11-02", "2026-11-03"]  # oldest first, yyyy-mm-dd
    assert match["recording_state"] == "completed"
    assert match["has_dictation"] is False
    assert datetime.fromisoformat(match["created_at"]) == T0


def test_a_hearing_with_two_recordings_on_one_day_lists_the_date_twice_so_the_count_and_the_dates_agree(client, engine):
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, date(2026, 11, 2))
    _day(engine, hearing_id, date(2026, 11, 2))

    [match] = _ask(client, "PA/01234/2026")

    assert (match["day_count"], match["day_dates"]) == (2, ["2026-11-02", "2026-11-02"])


def test_a_hearing_made_without_a_recording_has_no_days_and_no_recording_state(client, engine):
    hearing_id = _hearing(engine)

    [match] = _ask(client, "PA/01234/2026")

    assert (match["hearing_id"], match["day_count"], match["day_dates"], match["recording_state"]) == (
        str(hearing_id),
        0,
        [],
        "none",
    )


@pytest.mark.parametrize(
    ("statuses", "state"),
    [
        ([JobStatus.SUCCEEDED], "completed"),
        ([JobStatus.RUNNING], "processing"),
        ([JobStatus.PENDING], "processing"),
        ([JobStatus.FAILED], "failed"),
        ([JobStatus.SUCCEEDED, JobStatus.FAILED], "partial"),
        ([JobStatus.SUCCEEDED, JobStatus.RUNNING], "processing"),
    ],
)
def test_the_recording_state_is_the_hearing_status(client, engine, statuses, state):
    hearing_id = _hearing(engine)
    for number, status in enumerate(statuses):
        _day(engine, hearing_id, date(2026, 11, 2 + number), status)

    assert _ask(client, "PA/01234/2026")[0]["recording_state"] == state


RECORDERS_NAME = "audiostream0000_ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4"
AUTOMATIC = RECORDERS_NAME.removesuffix(".mp4").replace("_", "/")  # what the web made of the name before 459


def test_an_old_automatic_reference_is_matched_and_shown_as_the_case_number_in_the_recorders_name(client, engine):
    """DIAAT-459: what a judge sees is the case number in the file name, so that is what is compared and what is shown,
    for a hearing with no stored key and for a job from before hearings."""
    unkeyed = _hearing(engine, AUTOMATIC, key=None)
    _day(engine, unkeyed, metadata_={"case_reference": AUTOMATIC, "audio_file_name": RECORDERS_NAME})
    legacy = _day(
        engine, None, metadata_={"case_reference": AUTOMATIC, "audio_file_name": RECORDERS_NAME}, created_datetime=T0
    )

    found = _ask(client, "1234567 / 2024")

    assert sorted(_ids(found)) == sorted([str(unkeyed), str(legacy.id)])
    assert {item["case_reference"] for item in found} == {"1234567/2024"}
    assert _ask(client, AUTOMATIC) == []  # the long automatic text is no longer what the judge sees


# --- two matches: the judge chooses -----------------------------------------------------------------------------


def test_several_matches_are_all_returned_newest_first(client, engine):
    oldest = _hearing(engine, "PA/01234/2026", created=T0)
    newest = _hearing(engine, "pa 01234 2026", created=T0 + timedelta(days=2))
    middle = _hearing(engine, "PA_01234_2026", created=T0 + timedelta(days=1))

    found = _ask(client, "PA/01234/2026")

    assert _ids(found) == [str(newest), str(middle), str(oldest)]
    assert [item["case_reference"] for item in found] == ["pa 01234 2026", "PA_01234_2026", "PA/01234/2026"]


def test_matches_made_at_the_same_moment_come_in_a_fixed_order(client, engine):
    made = [_hearing(engine, created=T0) for _ in range(4)]

    first = _ids(_ask(client, "PA/01234/2026"))

    assert sorted(first) == sorted(str(h) for h in made)
    assert _ids(_ask(client, "PA/01234/2026")) == first


def test_at_most_ten_come_back_and_they_are_the_newest(client, engine):
    made = [_hearing(engine, created=T0 + timedelta(hours=n)) for n in range(13)]

    found = _ask(client, "PA/01234/2026")

    assert len(found) == hearings.MATCH_LIMIT == 10
    assert _ids(found) == [str(h) for h in reversed(made[3:])]


# --- only the caller's own, in the active jurisdiction (S-2.8, DIAAT-389) -------------------------------------------


def test_another_judges_identical_reference_is_not_returned(client, engine):
    _hearing(engine, user_id=OTHER_USER)
    mine = _hearing(engine)

    assert _ids(_ask(client, "PA/01234/2026")) == [str(mine)]


def test_nothing_says_that_another_judge_has_the_same_reference(client, engine):
    """Not even a count: with only their hearing, the answer is the answer for a reference nobody has."""
    _hearing(engine, user_id=OTHER_USER)

    assert _ask(client, "PA/01234/2026") == _ask(client, "nobody has this") == []


def test_a_hearing_in_another_jurisdiction_is_never_offered(client, engine):
    _hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
    _hearing(engine, jurisdiction_id=None)

    assert _ask(client, "PA/01234/2026") == []


def test_another_judges_legacy_job_and_unkeyed_hearing_are_not_returned_either(client, engine):
    _day(engine, None, user_id=OTHER_USER, metadata_={"case_reference": "PA/01234/2026"})
    _hearing(engine, key=None, user_id=OTHER_USER)
    _day(engine, None, jurisdiction_id=OTHER_JURISDICTION, metadata_={"case_reference": "PA/01234/2026"})
    _hearing(engine, key=None, jurisdiction_id=OTHER_JURISDICTION)

    assert _ask(client, "PA/01234/2026") == []


def test_another_judges_recording_days_do_not_count_as_a_days_of_mine(client, engine):
    mine = _hearing(engine)
    _day(engine, mine, date(2026, 11, 2))
    _day(engine, mine, date(2026, 11, 9), user_id=OTHER_USER)  # a day that is not its owner's is not read

    [match] = _ask(client, "PA/01234/2026")

    assert (match["day_count"], match["day_dates"]) == (1, ["2026-11-02"])


# --- the hearing being edited ------------------------------------------------------------------------------------


def test_exclude_hearing_leaves_out_the_hearing_being_edited(client, engine):
    editing = _hearing(engine)
    other = _hearing(engine, "pa 01234 2026", created=T0 - timedelta(days=1))

    assert _ids(_ask(client, "PA/01234/2026", exclude_hearing=str(editing))) == [str(other)]
    assert _ids(_ask(client, "PA/01234/2026")) == [str(editing), str(other)]


def test_excluding_the_only_match_gives_an_empty_list(client, engine):
    editing = _hearing(engine)

    assert _ask(client, "PA/01234/2026", exclude_hearing=str(editing)) == []


def test_excluding_someone_elses_or_an_unknown_hearing_changes_nothing_and_says_nothing(client, engine):
    theirs = _hearing(engine, user_id=OTHER_USER)
    mine = _hearing(engine)

    for excluded in (theirs, uuid4()):
        assert _ids(_ask(client, "PA/01234/2026", exclude_hearing=str(excluded))) == [str(mine)]
    assert _audit_denials(engine) == 0


def test_excluding_a_legacy_job_leaves_it_out(client, engine):
    job = _day(engine, None, metadata_={"case_reference": "PA/01234/2026"})

    assert _ask(client, "PA/01234/2026", exclude_hearing=str(job.id)) == []


def test_a_malformed_exclude_hearing_is_422(client):
    assert _post(client, "x", exclude_hearing="not-a-uuid").status_code == 422


def _audit_denials(engine) -> int:
    with Session(engine) as session:
        return len(session.exec(select(AuditLog).where(AuditLog.event_type == "ACCESS_DENIED")).all())


# --- a hearing with no stored key, and a job from before hearings (P-5) -------------------------------------------------


def test_a_hearing_with_no_stored_key_is_matched_by_its_shown_reference(client, engine):
    unkeyed = _hearing(engine, "PA 01234 2026", key=None)
    _hearing(engine, "PA/99999/2026", key=None)

    assert _ids(_ask(client, "PA/01234/2026")) == [str(unkeyed)]


def test_a_key_is_never_written_back_by_a_search(client, engine):
    unkeyed = _hearing(engine, key=None)

    _ask(client, "PA/01234/2026")

    with Session(engine) as session:
        assert session.get(Hearing, unkeyed).reference_key is None


def test_a_hearing_with_a_stored_key_is_matched_on_the_key_whatever_its_metadata_says(client, engine):
    """The stored key is the one compared: an unkeyed hearing is the only one whose key is worked out here."""
    stale = _hearing(engine, "OTHER/1", key="pa012342026")

    assert _ids(_ask(client, "PA/01234/2026")) == [str(stale)]


def test_a_legacy_one_day_job_with_no_hearing_row_is_suggested_with_its_own_id(client, engine):
    job = _day(engine, None, date(2026, 10, 30), metadata_={"case_reference": "PA/01234/2026"})

    [match] = _ask(client, "pa 01234 2026")

    assert match["hearing_id"] == str(job.id)
    assert (match["case_reference"], match["day_count"], match["day_dates"]) == (
        "PA/01234/2026",
        1,
        ["2026-10-30"],
    )
    assert (match["recording_state"], match["has_dictation"]) == ("completed", False)
    assert datetime.fromisoformat(match["created_at"]) == job.created_datetime.replace(tzinfo=UTC)


def test_a_legacy_job_with_another_reference_or_none_is_not_suggested(client, engine):
    _day(engine, None, metadata_={"case_reference": "PA/99999/2026"})
    _day(engine, None, metadata_={})
    _day(engine, None)

    assert _ask(client, "PA/01234/2026") == []


def test_a_legacy_job_is_listed_with_stored_hearings_newest_first(client, engine):
    old = _hearing(engine, created=T0 - timedelta(days=5))
    legacy = _day(
        engine,
        None,
        metadata_={"case_reference": "PA/01234/2026"},
        created_datetime=T0,
    )
    new = _hearing(engine, created=T0 + timedelta(days=1))

    assert _ids(_ask(client, "PA/01234/2026")) == [str(new), str(legacy.id), str(old)]


def test_a_legacy_job_that_has_been_stored_since_is_one_hearing_not_two(client, engine):
    """A job whose own hearing row exists (its ``hearing_id`` set) is that hearing: listed once, by its key."""
    hearing_id = _hearing(engine)
    with Session(engine) as session:
        session.add(
            SpeechBatchJob(
                id=hearing_id,
                audio_url="https://client.example/x.wav",
                status=JobStatus.SUCCEEDED,
                user_id=USER_ID,
                jurisdiction_id=IAC_JURISDICTION_ID,
                hearing_id=hearing_id,
                metadata_={"case_reference": "PA/01234/2026"},
            )
        )
        session.commit()

    found = _ask(client, "PA/01234/2026")

    assert _ids(found) == [str(hearing_id)]
    assert found[0]["day_count"] == 1


def test_a_job_with_a_hearing_row_but_a_null_hearing_id_is_not_listed_twice(client, engine):
    """A pod from before the release can leave a job with no ``hearing_id`` whose id is also a hearing's."""
    hearing_id = _hearing(engine, "OTHER/1")
    with Session(engine) as session:
        session.add(
            SpeechBatchJob(
                id=hearing_id,
                audio_url="https://client.example/x.wav",
                status=JobStatus.SUCCEEDED,
                user_id=USER_ID,
                jurisdiction_id=IAC_JURISDICTION_ID,
                hearing_id=None,
                metadata_={"case_reference": "PA/01234/2026"},
            )
        )
        session.commit()

    assert _ask(client, "PA/01234/2026") == []  # the hearing row's key decides, as everywhere else
    assert _ids(_ask(client, "OTHER/1")) == [str(hearing_id)]


# --- a dictation -------------------------------------------------------------------------------------------------


def test_a_hearing_with_a_linked_dictation_says_so(client, engine):
    with_dictation = _hearing(engine, created=T0 + timedelta(days=1))
    without = _hearing(engine)
    _dictation(engine, with_dictation)
    _dictation(engine, with_dictation)  # several make no difference

    found = {item["hearing_id"]: item["has_dictation"] for item in _ask(client, "PA/01234/2026")}

    assert found == {str(with_dictation): True, str(without): False}


def test_another_judges_dictation_linked_to_my_hearing_does_not_count(client, engine):
    mine = _hearing(engine)
    _dictation(engine, mine, user_id=OTHER_USER)

    assert _ask(client, "PA/01234/2026")[0]["has_dictation"] is False


def test_with_dictation_switched_off_no_hearing_says_it_has_one(client, engine, monkeypatch):
    """R4: nothing is exposed through a side door that DIAAT-388 refuses."""
    hearing_id = _hearing(engine)
    _dictation(engine, hearing_id)
    monkeypatch.setenv("DICTATION_ENABLED", "false")
    settings_dictation.get_settings.cache_clear()

    [match] = _ask(client, "PA/01234/2026")

    assert (match["hearing_id"], match["has_dictation"]) == (str(hearing_id), False)


# --- nothing to match --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["", "   ", "///", " - _ . ", "\u200b", "\t\n"])
def test_a_reference_that_normalises_to_nothing_gives_an_empty_list(client, engine, typed):
    _hearing(engine, "///", key=None)  # a hearing whose reference is only punctuation has no key either
    _hearing(engine, None, key=None)
    _day(engine, None, metadata_={"case_reference": "---"})

    assert _ask(client, typed) == []


def test_the_case_reference_is_required(client):
    response = client.post(URL, content=b"{}", headers=OCTET_STREAM)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "case_reference"]


def test_a_reference_far_longer_than_any_is_422(client):
    assert _post(client, "A" * 1001).status_code == 422


def test_a_reference_of_the_longest_kind_still_matches(client, engine):
    reference = "A" * 200
    hearing_id = _hearing(engine, reference)

    assert _ids(_ask(client, reference)) == [str(hearing_id)]


# --- read-only ---------------------------------------------------------------------------------------------------


def test_a_search_writes_nothing_and_audits_nothing(client, engine):
    first = _hearing(engine)
    _hearing(engine, "pa 01234 2026", key=None)
    _day(engine, first, date(2026, 11, 2))
    _day(engine, None, metadata_={"case_reference": "PA/01234/2026"})
    _dictation(engine, first)
    before = _everything(engine)

    found = _ask(client, "PA/01234/2026", exclude_hearing=str(uuid4()))
    _ask(client, "nothing")
    _ask(client, "")

    assert len(found) == 3
    assert _everything(engine) == before


def test_the_answer_is_not_cached(client, engine):
    _hearing(engine)

    response = _post(client, "PA/01234/2026")

    assert response.headers["Cache-Control"] == "no-store"


# --- the flag, the permission, the jurisdiction's recordings switch --------------------------------------------------


def test_with_the_flag_off_nothing_is_suggested(client, engine, monkeypatch):
    _hearing(engine)
    monkeypatch.setenv("REDESIGN", "true")
    monkeypatch.setenv("HEARING_RECORDS", "false")
    settings_dictation.get_settings.cache_clear()

    response = _post(client, "PA/01234/2026")

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")


def test_in_a_simulated_production_environment_without_the_agreement_nothing_is_suggested(client, engine, monkeypatch):
    """D38: the flag is on, but the environment counts as production and the retention rule has not been agreed."""
    _hearing(engine)
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.delenv("HEARING_RETENTION_AGREED", raising=False)
    settings_dictation.get_settings.cache_clear()

    response = _post(client, "PA/01234/2026")

    assert (response.status_code, response.json()["detail"]["code"]) == (404, "hearing_records_off")


@pytest.mark.parametrize("role", ["LegalTextManager", "JurisdictionAdministrator"])
def test_an_administrator_cannot_ask(client, engine, app, role):
    _hearing(engine)
    _act_as(app, role)

    response = _post(client, "PA/01234/2026")

    assert (response.status_code, response.json()["detail"]["code"]) == (403, "permission_denied")


def test_the_dictation_switch_does_not_stop_the_search(client, engine, monkeypatch):
    """D34: the hearing-record routes have their own permission and never refuse for ``dictation_enabled``."""
    hearing_id = _hearing(engine)
    monkeypatch.setenv("DICTATION_ENABLED", "false")
    settings_dictation.get_settings.cache_clear()

    assert _ids(_ask(client, "PA/01234/2026")) == [str(hearing_id)]


def _recordings_off(monkeypatch) -> None:
    """The IAC without ``hearing_recordings``: the switch that makes the recording area (/api/v1) answer 404."""
    from tests.unit.jurisdiction_fixtures import iac_membership
    from transcribe_api.domain import jurisdictions
    from transcribe_api.domain.jurisdictions import JurisdictionFeatures, JurisdictionSettings

    def membership(code, role):
        if code != "IAC":
            return None
        settings = JurisdictionSettings(
            template="iac_decision", features=JurisdictionFeatures(hearing_recordings=False)
        )
        return dataclasses.replace(iac_membership(role), settings=settings)

    monkeypatch.setattr(jurisdictions, "_load_membership", membership)


def test_without_hearing_recordings_a_hearing_that_has_a_recording_day_is_not_offered(client, engine, monkeypatch):
    """The recording area answers 404 there (DIAAT-334), so a hearing made of recordings is not suggested; one made
    without a recording is."""
    with_day = _hearing(engine, created=T0 + timedelta(days=1))
    _day(engine, with_day, date(2026, 11, 2))
    legacy = _day(engine, None, metadata_={"case_reference": "PA/01234/2026"})
    without = _hearing(engine)
    assert set(_ids(_ask(client, "PA/01234/2026"))) == {str(with_day), str(legacy.id), str(without)}
    _recordings_off(monkeypatch)

    assert _ids(_ask(client, "PA/01234/2026")) == [str(without)]


# --- the route ---------------------------------------------------------------------------------------------------


def test_matches_is_not_taken_for_a_hearing_id(client):
    """Declared before ``/hearing-records/{hearing_id}``: a 200 list, not the 422 of a malformed id."""
    assert _post(client, "x").status_code == 200


def test_the_matches_route_declares_hearing_own_alone_and_comes_before_the_id_route(app):
    from tests.unit.test_permission_matrix import guarded, routes_of

    routes = [r for r in guarded(routes_of(app)[0]) if r.path == "/api/hearing-records/matches"]

    assert [(r.method, r.path) for r in routes] == [("POST", "/api/hearing-records/matches")]
    assert all(r.permission_sets() == {frozenset({"hearing.own"})} for r in routes)
    from transcribe_api.api import routes_hearing_records

    paths = [getattr(route, "path", "") for route in routes_hearing_records.router.routes]
    assert paths.index("/hearing-records/matches") < paths.index("/hearing-records/{hearing_id}")


# --- the reference travels in a body, never the URL (DIAAT-547 gate B1) -------------------------------------------


def test_the_search_is_a_post_and_the_old_query_string_form_is_gone(client, engine):
    """The reference in a query string lands in Front Door and uvicorn access logs on every pause in typing. The
    route no longer answers a GET: ``matches`` there falls to ``/{hearing_id}`` and is a malformed id."""
    _hearing(engine)

    response = client.get(URL, params={"case_reference": "PA/01234/2026"})

    assert response.status_code == 422
    assert "PA/01234/2026" not in response.text


def test_the_route_takes_no_query_string_parameter(app):
    operation = app.openapi()["paths"][URL]
    assert set(operation) == {"post"}
    assert [p for p in operation["post"].get("parameters", []) if p["in"] == "query"] == []
    assert set(operation["post"]["requestBody"]["content"]) == {"application/octet-stream", "application/json"}


def test_the_body_may_be_json_as_the_previous_release_sent_it(client, engine):
    hearing_id = _hearing(engine)

    response = client.post(URL, json={"case_reference": "PA/01234/2026"})

    assert (response.status_code, _ids(response.json())) == (200, [str(hearing_id)])


def test_any_other_content_type_is_415(client, engine):
    _hearing(engine)

    response = client.post(URL, content=b'{"case_reference": "x"}', headers={"Content-Type": "text/plain"})

    assert response.status_code == 415


def test_a_body_that_is_not_json_is_422_and_does_not_echo_it(client):
    response = client.post(URL, content=b"PA/01234/2026", headers=OCTET_STREAM)

    assert response.status_code == 422
    assert "PA/01234/2026" not in response.text


def test_a_field_that_is_not_part_of_the_search_is_422(client):
    assert _post(client, "x", owner="someone").status_code == 422


def test_a_body_over_sixteen_kilobytes_is_413(client):
    assert _post(client, "A" * (16 * 1024 + 1)).status_code == 413


def test_a_reference_that_looks_like_code_is_matched_like_any_other(client, engine):
    """What the octet-stream is for: free text the WAF would block in a JSON body or a URL. It is data here."""
    hearing_id = _hearing(engine, "select the reason from")

    assert _ids(_ask(client, "SELECT the reason FROM")) == [str(hearing_id)]


# --- the function ------------------------------------------------------------------------------------------------


def test_find_matches_does_not_load_a_transcript(engine):
    """P-17: the days are read without their transcripts, and raise if one is touched."""
    hearing_id = _hearing(engine)
    _day(engine, hearing_id, date(2026, 11, 2), transcript=[{"text": "never read"}])
    _day(engine, None, metadata_={"case_reference": "PA/01234/2026"}, transcript=[{"text": "never read"}])

    with Session(engine) as session:
        found = hearings.find_matches(session, USER_ID, IAC_JURISDICTION_ID, "PA/01234/2026")

    assert sorted(match.day_count for match in found) == [1, 1]


def test_find_matches_of_nothing_runs_no_query(engine):
    with Session(engine) as session:
        statements = []
        from sqlalchemy import event

        event.listen(session.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
        assert hearings.find_matches(session, USER_ID, IAC_JURISDICTION_ID, "///") == []
        assert hearings.find_matches(session, USER_ID, IAC_JURISDICTION_ID, 12345) == []  # type: ignore[arg-type]
    assert statements == []

"""DIAAT-428: a hearing and its days (domain/hearings.py), on SQLite.

The days of a hearing are in order of their hearing date, then of upload, then of id; a job from before
hearings (no hearing_id: written by the previous release during the rollout) is a one-day hearing whose id
is the job's; the hearing's status follows its days' (processing while any is, completed once all are,
failed if all failed, partial otherwise); the list is one row per hearing, newest upload first, and
carries no transcript.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine
from transcribe_api.domain import hearings, interface_recording
from transcribe_api.domain.models_dictation import Transcription
from transcribe_api.domain.models_recording import (
    BatchJobStatus,
    Hearing,
    HearingWorkspace,
    JobStatus,
    SpeechBatchJob,
    User,
)

IAC = UUID("00000000-0000-4000-8000-00000000000a")
OTHER_JURISDICTION = UUID("00000000-0000-4000-8000-00000000000b")
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "hearings.db")
    yield engine
    engine.dispose()


def _hearing(
    engine, *, hearing_id: UUID | None = None, user_id: UUID = USER_ID, jurisdiction_id: UUID = IAC, **metadata
) -> UUID:
    hearing = Hearing(id=hearing_id or uuid4(), user_id=user_id, jurisdiction_id=jurisdiction_id, metadata_=metadata)
    with Session(engine) as session:
        session.add(hearing)
        session.commit()
        return hearing.id


def _day(
    engine, hearing_id: UUID | None, *, day: date | None = None, created: datetime = T0, **fields
) -> SpeechBatchJob:
    return add_job(
        engine,
        hearing_id=hearing_id,
        hearing_date=day,
        created_datetime=created,
        source_blob_path=None,
        jurisdiction_id=fields.pop("jurisdiction_id", IAC),
        **fields,
    )


def test_a_job_without_a_hearing_is_a_one_day_hearing_with_its_own_id():
    job = SpeechBatchJob(audio_url="https://x/a.wav", created_datetime=datetime(2026, 7, 1, 23, 30, tzinfo=UTC))
    assert hearings.hearing_of(job) == job.id
    assert hearings.day_date(job) == date(2026, 7, 2)  # the upload's date in London (BST)

    job.hearing_id, job.hearing_date = uuid4(), date(2026, 6, 30)
    assert hearings.hearing_of(job) == job.hearing_id
    assert hearings.day_date(job) == date(2026, 6, 30)


def test_london_date_follows_the_clock_change():
    assert hearings.london_date(datetime(2026, 1, 1, 23, 30, tzinfo=UTC)) == date(2026, 1, 1)
    assert hearings.london_date(datetime(2026, 10, 24, 23, 0, tzinfo=UTC)) == date(2026, 10, 25)
    assert hearings.london_date(datetime(2026, 10, 25, 23, 0, tzinfo=UTC)) == date(2026, 10, 25)


def test_days_are_ordered_by_hearing_date_then_upload_then_id(engine):
    hearing_id = _hearing(engine)
    third = _day(engine, hearing_id, day=date(2026, 11, 3), created=T0)
    second_b = _day(engine, hearing_id, day=date(2026, 11, 2), created=T0 + timedelta(hours=2))
    first = _day(engine, hearing_id, day=date(2026, 11, 1), created=T0 + timedelta(hours=5))
    second_a = _day(engine, hearing_id, day=date(2026, 11, 2), created=T0 + timedelta(hours=1))
    _day(engine, _hearing(engine), day=date(2026, 11, 1))  # another hearing's

    with Session(engine) as session:
        days = hearings.days_of(session, hearing_id)

    assert [d.id for d in days] == [first.id, second_a.id, second_b.id, third.id]


def test_same_date_and_time_falls_back_to_the_id(engine):
    hearing_id = _hearing(engine)
    ids = sorted([uuid4(), uuid4()], key=str)
    for job_id in reversed(ids):
        _day(engine, hearing_id, day=date(2026, 11, 2), id=job_id)
    with Session(engine) as session:
        assert [d.id for d in hearings.days_of(session, hearing_id)] == ids


def test_the_days_of_a_job_from_before_hearings_are_that_job(engine):
    legacy = _day(engine, None)
    with Session(engine) as session:
        assert [d.id for d in hearings.days_of(session, legacy.id)] == [legacy.id]
        found = hearings.find_hearing(session, legacy.id)
    assert found is not None and not found.stored
    assert (found.id, found.user_id, found.jurisdiction_id) == (legacy.id, USER_ID, IAC)


def test_find_hearing_reads_the_row_and_says_nothing_of_an_unknown_id(engine):
    hearing_id = _hearing(engine, case_reference="PA/1", tribunal="Taylor House")
    with Session(engine) as session:
        found = hearings.find_hearing(session, hearing_id)
        assert hearings.find_hearing(session, uuid4()) is None
    assert found.stored and found.metadata == {"case_reference": "PA/1", "tribunal": "Taylor House"}


def test_a_job_that_belongs_to_a_hearing_is_not_a_hearing_of_its_own(engine):
    day = _day(engine, _hearing(engine))
    with Session(engine) as session:
        assert hearings.find_hearing(session, day.id) is None


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([JobStatus.SUCCEEDED, JobStatus.SUCCEEDED], "completed"),
        ([JobStatus.SUCCEEDED, JobStatus.RUNNING], "processing"),
        ([JobStatus.FAILED, JobStatus.PENDING], "processing"),
        ([JobStatus.SUBMITTED], "processing"),
        ([JobStatus.FAILED, JobStatus.FAILED], "failed"),
        ([JobStatus.SUCCEEDED, JobStatus.FAILED], "partial"),
        ([JobStatus.SUCCEEDED], "completed"),
    ],
)
def test_hearing_status_follows_its_days(statuses, expected):
    days = [SpeechBatchJob(audio_url="https://x/a.wav", status=s) for s in statuses]
    assert hearings.hearing_status(days) == expected


def test_day_state_groups_the_job_statuses():
    states = {s: hearings.day_state(SpeechBatchJob(audio_url="x", status=s)) for s in JobStatus}
    assert states == {
        JobStatus.PENDING: "processing",
        JobStatus.SUBMITTED: "processing",
        JobStatus.RUNNING: "processing",
        JobStatus.SUCCEEDED: "complete",
        JobStatus.FAILED: "failed",
    }


def test_the_list_is_one_entry_per_hearing_newest_upload_first_with_its_days_in_order(engine):
    older = _hearing(engine, case_reference="OLD")
    _day(engine, older, day=date(2026, 10, 1), created=T0 - timedelta(days=30))
    newer = _hearing(engine, case_reference="NEW")
    newer_day_2 = _day(engine, newer, day=date(2026, 11, 3), created=T0 - timedelta(days=2))
    newer_day_1 = _day(engine, newer, day=date(2026, 11, 2), created=T0 - timedelta(days=3))
    legacy = _day(engine, None, created=T0 - timedelta(days=10))
    appended_to_older = _day(engine, older, day=date(2026, 10, 2), created=T0)  # the latest upload of all
    _day(engine, _hearing(engine, user_id=uuid4()), user_id=uuid4())  # someone else's
    _day(engine, _hearing(engine, jurisdiction_id=OTHER_JURISDICTION), jurisdiction_id=OTHER_JURISDICTION)

    with Session(engine) as session:
        page, total = hearings.list_hearings_paginated(session, USER_ID, IAC, limit=10, offset=0)

    assert total == 3
    assert [entry.hearing.id for entry in page] == [older, newer, legacy.id]
    assert [d.id for d in page[0].days][-1] == appended_to_older.id
    assert [d.id for d in page[1].days] == [newer_day_1.id, newer_day_2.id]
    assert page[1].hearing.metadata == {"case_reference": "NEW"}
    assert not page[2].hearing.stored


def test_the_list_pages(engine):
    ids = []
    for i in range(3):
        hearing_id = _hearing(engine)
        _day(engine, hearing_id, created=T0 - timedelta(days=i))
        ids.append(hearing_id)
    with Session(engine) as session:
        page, total = hearings.list_hearings_paginated(session, USER_ID, IAC, limit=2, offset=1)
    assert total == 3
    assert [entry.hearing.id for entry in page] == ids[1:]


def test_the_list_does_not_load_transcripts(engine):
    hearing_id = _hearing(engine)
    _day(
        engine,
        hearing_id,
        status=JobStatus.SUCCEEDED,
        dialogue_entries=[{"speaker": "A", "text": "secret", "start_time": 0, "end_time": 1}],
    )
    with Session(engine) as session:
        (entry,), _ = hearings.list_hearings_paginated(session, USER_ID, IAC, limit=10, offset=0)
        (day,) = entry.days
        assert "dialogue_entries" not in day.__dict__


def test_the_hearing_goes_once_it_has_no_day_left(engine):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    with Session(engine) as session:
        assert hearings.delete_hearing_if_empty(session, hearing_id) is False  # it still has a day
        session.delete(session.get(SpeechBatchJob, day.id))
        session.commit()
        assert hearings.delete_hearing_if_empty(session, hearing_id) is True
        assert session.get(Hearing, hearing_id) is None


def _durable(engine, hearing_id: UUID) -> None:
    with Session(engine) as session:
        session.get(Hearing, hearing_id).durable = True
        session.commit()


def _workspace(engine, hearing_id: UUID) -> None:
    with Session(engine) as session:
        session.add(HearingWorkspace(hearing_id=hearing_id, transcript={}, form_data={}, updated_by=USER_ID))
        session.commit()


def _dictation(engine, hearing_id: UUID) -> UUID:
    with Session(engine) as session:
        row = Transcription(user_id=USER_ID, jurisdiction_id=IAC, title="Decision", hearing_id=hearing_id)
        session.add(row)
        session.commit()
        return row.id


def _hearing_and_workspace_are_kept(engine, hearing_id: UUID) -> bool:
    with Session(engine) as session:
        return session.get(Hearing, hearing_id) is not None and hearings.has_workspace(session, hearing_id)


def test_a_durable_hearing_with_a_workspace_and_a_dictation_outlives_its_last_day(engine):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    _durable(engine, hearing_id)
    _workspace(engine, hearing_id)
    dictation_id = _dictation(engine, hearing_id)
    with Session(engine) as session:
        session.delete(session.get(SpeechBatchJob, day.id))
        session.commit()
        assert hearings.delete_hearing_if_empty(session, hearing_id) is False
    assert _hearing_and_workspace_are_kept(engine, hearing_id)
    with Session(engine) as session:
        assert session.get(Transcription, dictation_id).hearing_id == hearing_id  # still linked


@pytest.mark.parametrize("what", ["durable", "workspace", "dictation"])
def test_any_one_of_durable_a_workspace_or_a_linked_dictation_keeps_the_hearing(engine, what):
    hearing_id = _hearing(engine)  # not durable: only the one thing below holds it
    {"durable": _durable, "workspace": _workspace, "dictation": _dictation}[what](engine, hearing_id)
    with Session(engine) as session:
        assert hearings.delete_hearing_if_empty(session, hearing_id) is False
        assert session.get(Hearing, hearing_id) is not None


def test_force_deletes_a_hearing_that_holds_more_than_its_days_but_never_one_that_has_a_day(engine):
    held = _hearing(engine)
    _durable(engine, held)
    _workspace(engine, held)
    with_day = _hearing(engine)
    _durable(engine, with_day)
    _day(engine, with_day)
    with Session(engine) as session:
        assert hearings.delete_hearing_if_empty(session, with_day, force=True) is False
        assert session.get(Hearing, with_day) is not None
        assert hearings.delete_hearing_if_empty(session, held, force=True) is True
        assert session.get(Hearing, held) is None


def test_a_hearing_that_is_not_durable_and_holds_nothing_is_still_removed_with_its_last_day(engine):
    hearing_id = _hearing(engine)
    day = _day(engine, hearing_id)
    with Session(engine) as session:
        session.delete(session.get(SpeechBatchJob, day.id))
        session.commit()
        assert hearings.delete_hearing_if_empty(session, hearing_id) is True
        assert session.get(Hearing, hearing_id) is None


@pytest.mark.parametrize(("given", "dated"), [(None, date(2026, 7, 2)), (date(2026, 6, 30), date(2026, 6, 30))])
def test_a_job_from_before_hearings_is_stored_as_its_hearing_once_on_postgres(fresh_postgres, given, dated):
    created = datetime(2026, 7, 1, 23, 30, tzinfo=UTC)
    with Session(fresh_postgres) as session:
        job = SpeechBatchJob(
            audio_url="https://x/a.wav",
            created_datetime=created,
            hearing_date=given,
            metadata_={"case_reference": "PA/1"},
        )
        session.add(job)
        session.commit()
        record = hearings.find_hearing(session, job.id)
        hearings.store_unstored_hearing(session, record)
        hearings.store_unstored_hearing(session, record)  # a second request doing it at the same time

        stored = hearings.find_hearing(session, job.id, lock=True)
        session.refresh(job)
        assert stored.stored and stored.metadata == {"case_reference": "PA/1"}
        assert (job.hearing_id, job.hearing_date) == (job.id, dated)


# DIAAT-459: what a recording's file name says. Made-up names only.


def _named(started: str, file_index: int = 0) -> dict:
    return {"audio_file_name": f"ABC1-000-1234567-2024_{started}-UTC_{file_index}.mp4"}


def test_the_recordings_of_one_date_are_in_the_order_their_names_say_they_started(engine):
    hearing_id = _hearing(engine)
    on = date(2026, 12, 1)
    afternoon = _day(engine, hearing_id, day=on, created=T0, metadata_=_named("2026-12-01-14.05.30.000"))
    second_file = _day(
        engine, hearing_id, day=on, created=T0 + timedelta(hours=1), metadata_=_named("2026-12-01-10.02.11.000", 1)
    )
    first_file = _day(
        engine, hearing_id, day=on, created=T0 + timedelta(hours=2), metadata_=_named("2026-12-01-10.02.11.000", 0)
    )
    unnamed = _day(
        engine,
        hearing_id,
        day=on,
        created=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        metadata_={"audio_file_name": "a.mp3"},
    )
    next_day = _day(
        engine,
        hearing_id,
        day=date(2026, 12, 2),
        created=T0 - timedelta(days=9),
        metadata_=_named("2026-12-02-09.00.00.000"),
    )

    with Session(engine) as session:
        days = hearings.days_of(session, hearing_id)

    assert [d.id for d in days] == [first_file.id, second_file.id, unnamed.id, afternoon.id, next_day.id]


def test_the_date_a_day_was_given_comes_before_what_its_name_says(engine):
    hearing_id = _hearing(engine)
    given_later = _day(engine, hearing_id, day=date(2026, 12, 2), metadata_=_named("2026-12-01-09.00.00.000"))
    given_earlier = _day(engine, hearing_id, day=date(2026, 12, 1), metadata_=_named("2026-12-02-09.00.00.000"))
    with Session(engine) as session:
        assert [d.id for d in hearings.days_of(session, hearing_id)] == [given_earlier.id, given_later.id]


def test_each_day_has_its_dates_place_in_the_hearing_and_its_place_among_that_dates_recordings():
    def job(on: date, hour: int) -> SpeechBatchJob:
        return SpeechBatchJob(
            audio_url="https://x/a.wav", hearing_date=on, created_datetime=datetime(2026, 12, 9, hour, tzinfo=UTC)
        )

    days = hearings.order_days(
        [job(date(2026, 12, 4), 11), job(date(2026, 12, 1), 10), job(date(2026, 12, 2), 9), job(date(2026, 12, 1), 9)]
        + [job(date(2026, 12, 4), 9), job(date(2026, 12, 4), 10)]
    )

    places = [(p.hearing_day_number, p.recording_number, p.recordings_on_day) for p in hearings.places_of(days)]
    assert places == [(1, 1, 2), (1, 2, 2), (2, 1, 1), (3, 1, 3), (3, 2, 3), (3, 3, 3)]
    assert hearings.places_of([]) == []


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (_named("2026-12-01-14.05.30.000"), date(2026, 12, 1)),
        (_named("2026-07-01-23.30.00.000"), date(2026, 7, 2)),  # 00:30 on 2 July in London (BST)
        ({"audio_file_name": "a.mp3"}, None),
        ({"audio_file_name": "ABC1_0001-01-01-00.00.00.000-UTC_0.mp4"}, None),
        ({"audio_file_name": None}, None),
        ({}, None),
        (None, None),
    ],
)
def test_a_new_recording_can_be_dated_as_its_name_says_in_london(metadata, expected):
    assert hearings.date_named_in(metadata) == expected


MADE = "ABC1-000-1234567-2024/2026-12-01-14.05.30.000-UTC/0"
NAMED = "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4"


def test_a_hearing_is_given_its_typed_reference_and_keeps_the_rest_of_its_metadata(engine):
    hearing_id = _hearing(engine, case_reference=MADE, tribunal="Taylor House")
    with Session(engine) as session:
        assert hearings.name_hearing(session, hearings.find_hearing(session, hearing_id), "PA/1/2026")
        stored = session.get(Hearing, hearing_id)
        assert stored.metadata_ == {"case_reference": "PA/1/2026", "tribunal": "Taylor House"}
        assert stored.updated_datetime is not None


def test_a_hearing_is_named_while_a_day_is_being_added_to_it_on_postgres(fresh_postgres):
    hearing_id = _hearing(fresh_postgres, user_id=None, jurisdiction_id=None, case_reference="PA/1/2026")
    with Session(fresh_postgres) as adding, Session(fresh_postgres) as naming:
        hearings.find_hearing(adding, hearing_id, lock=True)  # held until the new day is committed
        naming.execute(text("SET LOCAL lock_timeout = '2s'"))
        assert hearings.name_hearing(naming, hearings.find_hearing(naming, hearing_id), "PA/2/2026")
        adding.commit()
    with Session(fresh_postgres) as session:
        assert session.get(Hearing, hearing_id).metadata_ == {"case_reference": "PA/2/2026"}


def test_a_hearing_is_named_over_what_was_committed_while_it_was_read_on_postgres(fresh_postgres):
    hearing_id = _hearing(
        fresh_postgres, user_id=None, jurisdiction_id=None, case_reference="PA/1/2026", tribunal="Taylor House"
    )
    with Session(fresh_postgres) as session:
        held = session.get(Hearing, hearing_id)
        record = hearings.find_hearing(session, hearing_id)
        assert held.metadata_["tribunal"] == "Taylor House"
        with fresh_postgres.begin() as other:
            other.execute(
                text("UPDATE hearing SET metadata = jsonb_set(metadata, '{tribunal}', '\"Field House\"') WHERE id = :id"),
                {"id": hearing_id},
            )
        assert hearings.name_hearing(session, record, "PA/2/2026")
    with Session(fresh_postgres) as session:
        assert session.get(Hearing, hearing_id).metadata_ == {"case_reference": "PA/2/2026", "tribunal": "Field House"}


def test_a_hearing_gone_before_it_is_named_is_not_named(engine):
    hearing_id = _hearing(engine)
    with Session(engine) as session:
        record = hearings.find_hearing(session, hearing_id)
        session.delete(session.get(Hearing, hearing_id))
        session.commit()
        assert hearings.name_hearing(session, record, "PA/1/2026") is False


def test_a_job_from_before_hearings_is_not_deleted_while_it_is_stored_to_be_named_on_postgres(
    fresh_postgres, monkeypatch
):
    with Session(fresh_postgres) as session:
        job = SpeechBatchJob(audio_url="https://x/a.wav", created_datetime=T0)
        session.add(job)
        session.commit()
        job_id = job.id
    storing = hearings.store_unstored_hearing

    def stored_while_a_delete_waits(session, record):
        with pytest.raises(OperationalError, match="lock timeout"), fresh_postgres.begin() as deleting:
            deleting.execute(text("SET LOCAL lock_timeout = '100ms'"))
            deleting.execute(text("DELETE FROM transcription_job WHERE id = :id"), {"id": record.id})
        storing(session, record)

    monkeypatch.setattr(hearings, "store_unstored_hearing", stored_while_a_delete_waits)

    with Session(fresh_postgres) as session:
        assert hearings.name_hearing(session, hearings.find_hearing(session, job_id), "PA/1/2026")
        assert session.get(SpeechBatchJob, job_id).hearing_id == job_id


def test_a_job_shows_the_case_number_in_its_name_for_a_reference_made_from_that_name():
    made = {"case_reference": MADE, "tribunal": "Taylor House", "audio_file_name": NAMED}
    typed = {"case_reference": "PA/1/2026", "audio_file_name": NAMED}
    assert hearings.job_metadata_shown(made) == {**made, "case_reference": "1234567/2024"}
    assert hearings.job_metadata_shown(typed) is typed
    assert hearings.job_metadata_shown({"case_reference": MADE}) == {"case_reference": MADE}
    assert hearings.job_metadata_shown({}) == {}
    assert hearings.job_metadata_shown(None) is None


# DIAAT-554 (0028): the normalised reference, the activity, and the command that backfills the key.


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("PA/01234/2026", "pa012342026"),
        ("pa 01234 2026", "pa012342026"),
        ("PA_01234_2026", "pa012342026"),
        ("  PA-01234-2026.  ", "pa012342026"),
        ("A/12", "a12"),
        ("A12", "a12"),  # equal, as D5 accepts: a suggestion, never an automatic link
        ("１２３/ＡＢＣ", "123abc"),  # full-width digits and letters (NFKC)
        ("٣٤٥/ب", "٣٤٥ب"),  # other scripts and their digits are kept, never stripped or transliterated
        ("Straße 1", "strasse1"),  # case-folded, not just lower-cased
        ("", None),
        ("   ", None),
        ("/ - _ .", None),
        (None, None),
        (12345, None),
        (["PA/1"], None),
        ({"case_reference": "PA/1"}, None),
    ],
)
def test_a_reference_is_normalised_to_letters_and_digits_folded(value, expected):
    assert hearings.normalise_reference(value) == expected


def test_a_long_reference_is_cut_at_200_characters():
    assert hearings.normalise_reference("A" * 300) == "a" * 200
    assert hearings.normalise_reference("ab/" * 150) == "ab" * 100  # cut after the punctuation is gone
    assert hearings.normalise_reference("A/" * 150) == "a" * 150  # under 200 once it is gone: whole


def test_the_key_is_of_the_reference_as_shown():
    assert hearings.reference_key_of("PA/1/2026", [NAMED]) == "pa12026"
    assert hearings.reference_key_of(MADE, [NAMED]) == "12345672024"  # an old automatic one shows as the case number
    assert hearings.reference_key_of(MADE, [None, "other.mp4"]) == hearings.normalise_reference(MADE)
    assert hearings.reference_key_of(None, [NAMED]) is None


def test_a_new_hearing_has_its_key_and_its_activity_and_is_not_durable(engine):
    hearing_id = uuid4()
    before = datetime.now(UTC) - timedelta(seconds=1)
    with Session(engine) as session:
        hearings.new_hearing(
            session,
            hearing_id=hearing_id,
            user_id=USER_ID,
            jurisdiction_id=IAC,
            metadata={"case_reference": "PA/01234/2026", "tribunal": "Taylor House", "audio_file_name": "a.mp3"},
        )
        session.commit()
    with Session(engine) as session:
        stored = session.get(Hearing, hearing_id)
        assert stored.reference_key == "pa012342026"
        assert stored.durable is False
        assert stored.create_key is None and stored.template_id is None and stored.hearing_date is None
        assert stored.metadata_ == {"case_reference": "PA/01234/2026", "tribunal": "Taylor House"}
        assert stored.last_activity_at.replace(tzinfo=UTC) >= before
        record = hearings.find_hearing(session, hearing_id)
        assert (record.reference_key, record.durable) == ("pa012342026", False)


def test_a_new_hearing_made_from_a_recorders_name_has_the_key_of_the_case_number_in_it(engine):
    hearing_id = uuid4()
    with Session(engine) as session:
        hearings.new_hearing(
            session,
            hearing_id=hearing_id,
            user_id=USER_ID,
            jurisdiction_id=IAC,
            metadata={"case_reference": MADE, "audio_file_name": NAMED},
        )
        session.commit()
        assert session.get(Hearing, hearing_id).reference_key == "12345672024"


def test_a_new_hearing_without_a_reference_has_no_key(engine):
    hearing_id = uuid4()
    with Session(engine) as session:
        hearings.new_hearing(session, hearing_id=hearing_id, user_id=USER_ID, jurisdiction_id=IAC, metadata={})
        session.commit()
        assert session.get(Hearing, hearing_id).reference_key is None


def test_naming_a_hearing_sets_its_key_and_its_activity(engine):
    hearing_id = _hearing(engine, case_reference="old")
    with Session(engine) as session:
        session.execute(
            text("UPDATE hearing SET reference_key = 'old', last_activity_at = '2020-01-01 00:00:00' WHERE id = :id"),
            {"id": hearing_id.hex},
        )
        session.commit()
        assert hearings.name_hearing(session, hearings.find_hearing(session, hearing_id), "PA/01234/2026")
        stored = session.get(Hearing, hearing_id)
        assert stored.reference_key == "pa012342026"
        assert stored.last_activity_at.replace(tzinfo=UTC) > datetime(2026, 1, 1, tzinfo=UTC)


def test_naming_a_hearing_with_the_reference_made_from_its_days_file_name_keys_the_case_number(engine):
    hearing_id = _hearing(engine, case_reference="x")
    _day(engine, hearing_id, metadata_={"audio_file_name": NAMED})
    with Session(engine) as session:
        assert hearings.name_hearing(session, hearings.find_hearing(session, hearing_id), MADE)
        assert session.get(Hearing, hearing_id).reference_key == "12345672024"


def test_naming_a_hearing_keeps_what_the_hearing_holds_besides(engine):
    hearing_id = _hearing(engine)
    when, template = date(2026, 12, 1), uuid4()
    with Session(engine) as session:
        stored = session.get(Hearing, hearing_id)
        stored.hearing_date, stored.template_id, stored.template_revision, stored.durable = when, template, "r1", True
        session.add(stored)
        session.commit()
        assert hearings.name_hearing(session, hearings.find_hearing(session, hearing_id), "PA/1")
        stored = session.get(Hearing, hearing_id)
        assert (stored.hearing_date, stored.template_id, stored.template_revision, stored.durable) == (
            when,
            template,
            "r1",
            True,
        )


def test_naming_a_job_from_before_hearings_stores_it_with_its_key(engine):
    job = _day(engine, None, metadata_={"case_reference": "x", "audio_file_name": "a.mp3"})
    with Session(engine) as session:
        assert hearings.name_hearing(session, hearings.find_hearing(session, job.id), "PA/7")
        stored = session.get(Hearing, job.id)
        assert (stored.reference_key, stored.last_activity_at is not None) == ("pa7", True)


def test_a_job_from_before_hearings_stored_as_a_hearing_has_an_activity_to_sort_by(engine):
    job = _day(engine, None, created=T0)
    with Session(engine) as session:
        hearings.store_unstored_hearing(session, hearings.find_hearing(session, job.id))
        stored = session.get(Hearing, job.id)
        assert stored.last_activity_at.replace(tzinfo=UTC) == T0
        assert stored.durable is False and stored.reference_key is None


def test_touching_a_hearing_sets_its_activity(engine):
    hearing_id = _hearing(engine)
    with Session(engine) as session:
        assert session.get(Hearing, hearing_id).last_activity_at is None
        hearings.touch_hearing(session, hearing_id)
        session.commit()
        session.expire_all()
        stored = session.get(Hearing, hearing_id)
        assert stored.last_activity_at is not None and stored.updated_datetime is not None


def test_activity_is_not_rewritten_within_30_seconds(engine):
    hearing_id = _hearing(engine)
    with Session(engine) as session:
        assert hearings.touch_activity(session, hearing_id, T0) is True  # none yet
        assert hearings.touch_activity(session, hearing_id, T0 + timedelta(seconds=29)) is False
        assert hearings.touch_activity(session, hearing_id, T0 + timedelta(seconds=30)) is False  # not older than 30 s
        assert hearings.touch_activity(session, hearing_id, T0 + timedelta(seconds=31)) is True
        session.commit()
        session.expire_all()
        assert session.get(Hearing, hearing_id).last_activity_at.replace(tzinfo=UTC) == T0 + timedelta(seconds=31)


def test_activity_defaults_to_now(engine):
    hearing_id = _hearing(engine)
    with Session(engine) as session:
        assert hearings.touch_activity(session, hearing_id)
        session.commit()
        session.expire_all()
        assert abs(session.get(Hearing, hearing_id).last_activity_at.replace(tzinfo=UTC) - datetime.now(UTC)) < timedelta(
            seconds=10
        )


def test_touching_the_activity_of_a_hearing_that_is_gone_or_not_stored_writes_nothing(engine):
    job = _day(engine, None)
    with Session(engine) as session:
        assert hearings.touch_activity(session, uuid4(), T0) is False
        assert hearings.touch_activity(session, job.id, T0) is False  # a job from before hearings has no row


def _activity(engine, hearing_id: UUID):
    with Session(engine) as session:
        return session.get(Hearing, hearing_id).last_activity_at


@pytest.mark.parametrize(
    "finish",
    [
        pytest.param(
            lambda s, job: interface_recording.save_job_results(s, job.id, [], BatchJobStatus.SUCCEEDED), id="saved"
        ),
        pytest.param(lambda s, job: interface_recording.mark_job_error(s, job.id, "boom"), id="errored"),
        pytest.param(
            lambda s, job: interface_recording.complete_multipart_job(
                s,
                job.id,
                [],
                transcription_duration_seconds=1.0,
                model_identifier=None,
                model_display_name=None,
                provenance=None,
            ),
            id="multipart-completed",
        ),
        pytest.param(lambda s, job: interface_recording.fail_multipart_job(s, job.id, "boom"), id="multipart-failed"),
    ],
)
def test_a_day_that_finishes_or_fails_is_activity_in_its_hearing(engine, finish):
    hearing_id = _hearing(engine)
    job = _day(engine, hearing_id, status=JobStatus.SUBMITTED)
    assert _activity(engine, hearing_id) is None
    with Session(engine) as session:
        finish(session, job)
    assert _activity(engine, hearing_id) is not None


def test_a_day_whose_preparation_fails_is_activity_in_its_hearing(engine):
    hearing_id = _hearing(engine)
    job = _day(engine, hearing_id, status=JobStatus.PENDING)
    with Session(engine) as session:
        assert interface_recording.mark_preparation_failed(session, job.id, "no audio")
    assert _activity(engine, hearing_id) is not None


def test_a_job_that_was_already_finished_does_not_touch_its_hearing_again(engine):
    hearing_id = _hearing(engine)
    job = _day(engine, hearing_id, status=JobStatus.SUCCEEDED)
    with Session(engine) as session:
        assert interface_recording.fail_multipart_job(session, job.id, "late") is False
    assert _activity(engine, hearing_id) is None


def test_a_job_from_before_hearings_finishing_touches_nothing_and_does_not_fail(engine):
    job = _day(engine, None, status=JobStatus.SUBMITTED)
    with Session(engine) as session:
        interface_recording.mark_job_error(session, job.id, "boom")
    with Session(engine) as session:
        assert session.get(SpeechBatchJob, job.id).status == JobStatus.FAILED


# The backfill command.


def _unkeyed(engine, *, user_id: UUID = USER_ID, jurisdiction_id: UUID = IAC, file_name: str | None = None, **metadata):
    hearing_id = _hearing(engine, user_id=user_id, jurisdiction_id=jurisdiction_id, **metadata)
    if file_name:
        _day(engine, hearing_id, metadata_={"audio_file_name": file_name})
    return hearing_id


def _snapshot(engine) -> list[tuple]:
    with Session(engine) as session:
        return sorted(
            (str(h.id), str(h.user_id), repr(h.metadata_), h.reference_key, h.updated_datetime, h.last_activity_at, h.durable)
            for h in session.exec(select(Hearing)).all()
        )


def _keys(engine) -> dict[UUID, str | None]:
    with Session(engine) as session:
        return {h.id: h.reference_key for h in session.exec(select(Hearing)).all()}


def test_the_backfill_dry_run_writes_nothing_and_counts(engine):
    _unkeyed(engine, case_reference="PA/1/2026")
    _unkeyed(engine, case_reference="pa 1 2026")  # the same key: ambiguous
    _unkeyed(engine, case_reference="PA/2/2026")
    _unkeyed(engine)  # no reference
    _unkeyed(engine, case_reference="  /  ")  # nothing left
    before = _snapshot(engine)

    with Session(engine) as session:
        report = hearings.backfill_reference_keys(session, dry_run=True)

    assert _snapshot(engine) == before
    assert report == hearings.BackfillReport(
        dry_run=True,
        hearings=5,
        with_reference=3,
        without_reference=2,
        written=0,
        ambiguous_groups=1,
        ambiguous_hearings=2,
        largest_group=2,
    )


def test_the_backfill_writes_only_the_key(engine):
    a = _unkeyed(engine, case_reference="PA/1/2026", tribunal="Taylor House")
    b = _unkeyed(engine, case_reference=MADE, file_name=NAMED)  # keyed on the case number the judge sees
    c = _unkeyed(engine)
    with Session(engine) as session:
        session.get(Hearing, a).durable = True
        session.commit()
    before = {row[0]: row for row in _snapshot(engine)}

    with Session(engine) as session:
        report = hearings.backfill_reference_keys(session)

    assert report.written == 2 and report.without_reference == 1 and not report.dry_run
    assert _keys(engine) == {a: "pa12026", b: "12345672024", c: None}
    after = {row[0]: row for row in _snapshot(engine)}
    for hearing_id in before:  # everything but the key is as it was, the dates included
        assert after[hearing_id][:3] == before[hearing_id][:3]
        assert after[hearing_id][4:] == before[hearing_id][4:]


def test_the_backfill_is_idempotent(engine):
    _unkeyed(engine, case_reference="PA/1/2026")
    _unkeyed(engine)
    with Session(engine) as session:
        first = hearings.backfill_reference_keys(session)
    after_first = _snapshot(engine)
    with Session(engine) as session:
        second = hearings.backfill_reference_keys(session)

    assert (first.written, second.written) == (1, 0)
    assert second.hearings == 1  # only the one with nothing to normalise is looked at again
    assert _snapshot(engine) == after_first


def test_the_backfill_is_resumable_and_never_overwrites_a_key(engine):
    ids = [_unkeyed(engine, case_reference=f"PA/{n}/2026") for n in range(1, 6)]
    kept = _unkeyed(engine, case_reference="PA/9/2026")
    with Session(engine) as session:
        session.get(Hearing, kept).reference_key = "chosen"
        session.commit()

    with Session(engine) as session:
        first = hearings.backfill_reference_keys(session, limit=2, batch_size=1)
    assert (first.hearings, first.written) == (2, 2)
    assert sum(key is not None for hearing_id, key in _keys(engine).items() if hearing_id in ids) == 2

    with Session(engine) as session:
        rest = hearings.backfill_reference_keys(session, batch_size=2)
    assert rest.written == 3
    keys = _keys(engine)
    assert [keys[i] for i in ids] == [f"pa{n}2026" for n in range(1, 6)]
    assert keys[kept] == "chosen"


def test_two_hearings_of_one_user_sharing_a_key_are_reported_and_left_apart(engine):
    a = _unkeyed(engine, case_reference="PA/1/2026")
    b = _unkeyed(engine, case_reference="PA 1 2026")

    with Session(engine) as session:
        report = hearings.backfill_reference_keys(session)

    assert (report.ambiguous_groups, report.ambiguous_hearings, report.largest_group) == (1, 2, 2)
    assert _keys(engine) == {a: "pa12026", b: "pa12026"}  # both keyed, neither merged, linked or deleted
    with Session(engine) as session:
        assert len(session.exec(select(Hearing)).all()) == 2


def test_a_hearing_already_keyed_counts_in_a_group_with_one_that_is_keyed_now(engine):
    _unkeyed(engine, case_reference="PA/1/2026")
    with Session(engine) as session:
        hearings.backfill_reference_keys(session)
    _unkeyed(engine, case_reference="pa-1-2026")

    with Session(engine) as session:
        report = hearings.backfill_reference_keys(session, dry_run=True)

    assert (report.hearings, report.ambiguous_groups, report.ambiguous_hearings) == (1, 1, 2)


def test_hearings_of_two_users_or_two_jurisdictions_sharing_a_key_are_not_ambiguous(engine):
    other_user = UUID("00000000-0000-0000-0000-000000000003")
    _unkeyed(engine, case_reference="PA/1/2026")
    _unkeyed(engine, case_reference="PA/1/2026", user_id=other_user)
    _unkeyed(engine, case_reference="PA/1/2026", jurisdiction_id=OTHER_JURISDICTION)
    _unkeyed(engine, case_reference="PA/1/2026", user_id=None)  # no owner: nobody to suggest it to

    with Session(engine) as session:
        report = hearings.backfill_reference_keys(session)

    assert (report.written, report.ambiguous_groups, report.ambiguous_hearings) == (4, 0, 0)


def test_the_command_prints_a_dry_run_report_as_text_and_as_json(engine):
    _unkeyed(engine, case_reference="PA/1/2026")
    _unkeyed(engine, case_reference="PA 1 2026")
    before = _snapshot(engine)

    with Session(engine) as session:
        text_report = hearings.run(["backfill-reference-keys", "--dry-run"], session)
        as_json = json.loads(hearings.run(["backfill-reference-keys", "--dry-run", "--json", "--limit", "10"], session))

    assert "Dry run: nothing was written." in text_report
    assert "sharing a key for one user and jurisdiction: 1 (2 hearings, largest 2)" in text_report
    assert as_json == {
        "dry_run": True,
        "hearings": 2,
        "with_reference": 2,
        "without_reference": 0,
        "written": 0,
        "ambiguous_groups": 1,
        "ambiguous_hearings": 2,
        "largest_group": 2,
        # DIAAT-554 part c: the same counts for dictations (none here).
        "dictations": 0,
        "dictations_with_reference": 0,
        "dictations_without_reference": 0,
        "dictations_written": 0,
    }
    assert "pa12026" not in text_report and "PA/1" not in text_report  # counts only, never a reference
    assert _snapshot(engine) == before


def test_the_command_refuses_a_limit_below_one_and_a_missing_command(engine):
    with Session(engine) as session:
        for argv in (["backfill-reference-keys", "--limit", "0"], []):
            with pytest.raises(SystemExit):
                hearings.run(argv, session)


def test_the_backfill_works_on_postgres_in_batches(fresh_postgres):
    with Session(fresh_postgres) as session:
        session.add(User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge"))
        session.commit()
        jurisdiction = session.execute(text("SELECT id FROM jurisdiction LIMIT 1")).scalar_one()
    users = [
        _hearing(fresh_postgres, jurisdiction_id=jurisdiction, case_reference=f"PA/{n % 3}/2026") for n in range(7)
    ]
    _hearing(fresh_postgres, jurisdiction_id=jurisdiction)
    with Session(fresh_postgres) as session:
        dry = hearings.backfill_reference_keys(session, dry_run=True, batch_size=3)
        assert (dry.written, dry.with_reference, dry.without_reference, dry.ambiguous_groups) == (0, 7, 1, 3)
        assert all(key is None for key in _keys(fresh_postgres).values())
        report = hearings.backfill_reference_keys(session, batch_size=3)
    assert (report.written, report.ambiguous_hearings) == (7, 7)
    keys = _keys(fresh_postgres)
    assert sorted(keys[i] for i in users) == sorted(f"pa{n % 3}2026" for n in range(7))


# DIAAT-554 part b: the own-record check, the case reference rules, creating and editing a hearing -----------------

OTHER_USER = UUID("00000000-0000-4000-8000-0000000000b2")


@pytest.mark.parametrize(
    ("typed", "kept"),
    [("PA/1", "PA/1"), ("  PA/1  ", "PA/1"), ("x" * 200, "x" * 200), ("a b c", "a b c"), ("é", "é")],
)
def test_a_case_reference_is_trimmed_and_kept(typed, kept):
    assert hearings.validate_case_reference(typed) == kept


@pytest.mark.parametrize(
    ("typed", "message"),
    [
        ("", "case_reference must not be empty"),
        (" \t ", "case_reference must not be empty"),
        ("x" * 201, "case_reference must be at most 200 characters"),
        ("a\nb", "case_reference must be one line of text"),
        ("a\u200bb", "case_reference must be one line of text"),
        ("a\u2028b", "case_reference must be one line of text"),
        ("a\u2029b", "case_reference must be one line of text"),
        ("a\ud800b", "case_reference must be one line of text"),
    ],
)
def test_a_case_reference_that_is_not_one_line_of_1_to_200_characters_is_refused(typed, message):
    with pytest.raises(ValueError, match=message):
        hearings.validate_case_reference(typed)


def test_the_live_routes_request_gives_the_same_answer_as_the_shared_check():
    from transcribe_api.api.routes_recording import CaseReferenceRequest

    for typed in ("  PA/1 ", "x" * 201, "", "a\nb"):
        try:
            expected = hearings.validate_case_reference(typed)
        except ValueError as error:
            with pytest.raises(ValueError, match=str(error)):
                CaseReferenceRequest(case_reference=typed)
        else:
            assert CaseReferenceRequest(case_reference=typed).case_reference == expected


def _record(**fields) -> hearings.HearingRecord:
    return hearings.HearingRecord(uuid4(), fields.pop("user_id", USER_ID), fields.pop("jurisdiction_id", IAC), **fields)


def test_a_hearing_is_the_callers_only_when_it_is_theirs_and_in_this_jurisdiction():
    assert hearings.hearing_access(_record(), USER_ID, IAC) == "ok"
    assert hearings.hearing_access(None, USER_ID, IAC) == "missing"
    assert hearings.hearing_access(_record(user_id=OTHER_USER), USER_ID, IAC) == "not_owner"
    assert hearings.hearing_access(_record(user_id=None), USER_ID, IAC) == "legacy_job"
    assert hearings.hearing_access(_record(jurisdiction_id=OTHER_JURISDICTION), USER_ID, IAC) == "other_jurisdiction"


def test_own_hearing_finds_the_callers_hearing_and_a_legacy_job_and_nothing_else(engine):
    mine = _hearing(engine)
    theirs = _hearing(engine, user_id=OTHER_USER)
    elsewhere = _hearing(engine, jurisdiction_id=OTHER_JURISDICTION)
    legacy = _day(engine, None)
    someone_elses_legacy = _day(engine, None, user_id=OTHER_USER)
    before = _snapshot(engine)

    with Session(engine) as session:
        assert hearings.own_hearing(session, mine, USER_ID, IAC).id == mine
        assert hearings.own_hearing(session, legacy.id, USER_ID, IAC).stored is False
        for hearing_id in (theirs, elsewhere, someone_elses_legacy.id, uuid4()):
            assert hearings.own_hearing(session, hearing_id, USER_ID, IAC) is None
    assert _snapshot(engine) == before  # nothing is written


def test_a_hearing_is_made_durable_with_its_reference_key_and_no_day(engine):
    with Session(engine) as session:
        record, created = hearings.create_hearing(
            session,
            user_id=USER_ID,
            jurisdiction_id=IAC,
            case_reference="PA/01234/2026",
            hearing_date=date(2026, 12, 1),
        )
    assert created and (record.durable, record.stored) == (True, True)
    with Session(engine) as session:
        row = session.get(Hearing, record.id)
        assert (row.metadata_, row.reference_key, row.hearing_date) == (
            {"case_reference": "PA/01234/2026"},
            "pa012342026",
            date(2026, 12, 1),
        )
        assert (row.create_key, row.template_id, row.last_activity_at is not None) == (None, None, True)
        assert hearings.day_count(session, record.id) == 0


def test_without_a_key_every_call_makes_a_hearing(engine):
    with Session(engine) as session:
        first, _ = hearings.create_hearing(session, user_id=USER_ID, jurisdiction_id=IAC, case_reference="A")
        second, _ = hearings.create_hearing(session, user_id=USER_ID, jurisdiction_id=IAC, case_reference="A")
    assert first.id != second.id


def test_a_retry_with_the_key_gets_the_same_hearing(engine):
    with Session(engine) as session:
        first, created_first = hearings.create_hearing(
            session, user_id=USER_ID, jurisdiction_id=IAC, case_reference="A", create_key="k1"
        )
        again, created_again = hearings.create_hearing(
            session, user_id=USER_ID, jurisdiction_id=IAC, case_reference="B", create_key="k1"
        )
    assert (created_first, created_again, again.id) == (True, False, first.id)
    assert again.metadata == {"case_reference": "A"}


def test_a_key_used_in_another_jurisdiction_is_refused(engine):
    with Session(engine) as session:
        hearings.create_hearing(session, user_id=USER_ID, jurisdiction_id=OTHER_JURISDICTION, case_reference="A", create_key="k")
        with pytest.raises(hearings.IdempotencyKeyUsed):
            hearings.create_hearing(session, user_id=USER_ID, jurisdiction_id=IAC, case_reference="A", create_key="k")
        assert hearings.hearing_for_create_key(session, USER_ID, OTHER_JURISDICTION, "k") is not None
        assert hearings.hearing_for_create_key(session, USER_ID, OTHER_JURISDICTION, "other") is None
        assert hearings.hearing_for_create_key(session, OTHER_USER, IAC, "k") is None


def test_edit_hearing_changes_only_what_it_is_given_and_says_what_changed(engine):
    hearing_id = _hearing(engine, case_reference="PA/1")
    template_id = uuid4()
    with Session(engine) as session:
        record = hearings.find_hearing(session, hearing_id)
        assert hearings.edit_hearing(session, record) == []  # nothing asked
        assert hearings.edit_hearing(session, record, hearing_date=date(2026, 12, 1)) == ["hearing_date"]
        assert hearings.edit_hearing(session, record, hearing_date=date(2026, 12, 1)) == []
        assert hearings.edit_hearing(session, record, template_id=template_id, template_revision="r1") == ["template"]
        assert hearings.edit_hearing(session, record, template_revision="r2") == ["template"]  # the pin's revision alone
        assert hearings.edit_hearing(session, record, template_id=template_id, template_revision="r2") == []
        both = hearings.edit_hearing(session, record, hearing_date=None, template_id=None)
        assert both == ["hearing_date", "template"]
    with Session(engine) as session:
        row = session.get(Hearing, hearing_id)
        assert (row.hearing_date, row.template_id, row.template_revision) == (None, None, None)
        assert row.metadata_ == {"case_reference": "PA/1"} and row.updated_datetime is not None


def test_edit_hearing_stores_a_job_from_before_hearings_and_reports_a_hearing_that_is_gone(engine):
    legacy = _day(engine, None, status=JobStatus.SUCCEEDED)
    with Session(engine) as session:
        record = hearings.find_hearing(session, legacy.id)
        assert hearings.edit_hearing(session, record, hearing_date=date(2026, 12, 1)) == ["hearing_date"]
        assert session.get(Hearing, legacy.id).hearing_date == date(2026, 12, 1)
        gone = hearings.find_hearing(session, _hearing(engine))
        session.execute(text("DELETE FROM hearing"))
        session.commit()
        assert hearings.edit_hearing(session, gone, hearing_date=date(2026, 12, 2)) is None


def test_the_last_template_is_the_newest_hearings_in_this_jurisdiction_for_this_user(engine):
    old, new, other = uuid4(), uuid4(), uuid4()
    with Session(engine) as session:
        assert hearings.last_template_id(session, USER_ID, IAC) is None
        for owner, jurisdiction, template, at in (
            (USER_ID, IAC, old, T0),
            (USER_ID, IAC, new, T0 + timedelta(hours=1)),
            (USER_ID, IAC, None, T0 + timedelta(hours=2)),
            (OTHER_USER, IAC, other, T0 + timedelta(hours=3)),
            (USER_ID, OTHER_JURISDICTION, other, T0 + timedelta(hours=4)),
        ):
            session.add(
                Hearing(user_id=owner, jurisdiction_id=jurisdiction, template_id=template, created_datetime=at)
            )
        session.commit()
        assert hearings.last_template_id(session, USER_ID, IAC) == new


# --- delete_hearing_records: the hearing and what belongs to it (backend-18, D4) -----------------------------------


def test_delete_hearing_records_takes_the_workspace_unlinks_the_dictations_and_says_what_it_did(engine):
    held = _hearing(engine)
    _workspace(engine, held)
    first, second = _dictation(engine, held), _dictation(engine, held)
    with Session(engine) as session:
        deleted = hearings.delete_hearing_records(session, held)
        assert deleted == hearings.HearingDeletion(workspace=True, decision=False, dictations_unlinked=2)
        assert deleted.as_detail() == {"workspace": True, "decision": False, "dictations_unlinked": 2}
        assert session.get(Hearing, held) is None
        assert session.exec(select(HearingWorkspace)).all() == []
        assert [session.get(Transcription, key).hearing_id for key in (first, second)] == [None, None]


def test_delete_hearing_records_changes_nothing_while_a_day_is_left(engine):
    held = _hearing(engine)
    _day(engine, held)
    _workspace(engine, held)
    dictation = _dictation(engine, held)
    with Session(engine) as session:
        assert hearings.delete_hearing_records(session, held) is None
        assert session.get(Hearing, held) is not None
        assert len(session.exec(select(HearingWorkspace)).all()) == 1
        assert session.get(Transcription, dictation).hearing_id == held


def test_delete_hearing_records_of_a_hearing_with_nothing_is_a_plain_delete(engine):
    bare = _hearing(engine)
    with Session(engine) as session:
        deleted = hearings.delete_hearing_records(session, bare)
        assert deleted == hearings.HearingDeletion(workspace=False, decision=False, dictations_unlinked=0)
        assert session.get(Hearing, bare) is None

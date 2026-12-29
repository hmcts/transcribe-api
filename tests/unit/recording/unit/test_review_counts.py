"""DIAAT-549b, D29: the passages still to check, from a cache on the job row, without loading transcripts.

``domain/review_counts.py`` answers from ``transcription_job.review_counts`` when its threshold, announcements flag
and basis (the job's ``updated_datetime``) still match, repairs one job at a time otherwise (a read of that job's
transcript column and a write of that column only), repairs at most ``MAX_REPAIRS`` jobs a call, and answers ``None``
for a job that is not succeeded. The number is what ``JobResponse.accuracy.low_confidence_count`` says for the same
job. Every transcript is made up.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect
from sqlmodel import Session, select

from tests.unit.recording.blob_stores import install_memory_blob_storage
from tests.unit.recording.unit.async_upload_helpers import USER_ID, add_job, new_engine, reload_job
from tests.unit.recording.unit.audio.announcement_helpers import JUDGE, azure_phrase, stored, waiting_room
from transcribe_api.api import routes_recording
from transcribe_api.api.app import create_app
from transcribe_api.domain import feature_flags, review_counts
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_recording import get_current_user
from transcribe_api.domain.interface_recording import without_transcripts
from transcribe_api.domain.models_recording import JobStatus, SpeechBatchJob, User
from transcribe_api.runtime.db_recording import get_session
from transcribe_api.runtime.settings_recording import get_settings

THRESHOLD = 0.65


def _passage(text: str = "words", *, start: float = 0.0, confidence: float | None = 0.4, **fields) -> dict:
    return {
        "id": f"seg_{uuid4().hex}",
        "speaker": "Judge",
        "text": text,
        "start_time": start,
        "end_time": start + 2,
        "confidence": confidence,
        **fields,
    }


def _entries(low: int, high: int = 0) -> list[dict]:
    """``low`` passages under the threshold and ``high`` over it, in time order."""
    return [_passage(f"passage {n}", start=n * 3.0, confidence=0.4 if n < low else 0.95) for n in range(low + high)]


@pytest.fixture
def engine(tmp_path):
    engine = new_engine(tmp_path / "review-counts.db")
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _job(engine, entries=None, **fields) -> SpeechBatchJob:
    fields.setdefault("status", JobStatus.SUCCEEDED)
    if fields["status"] == JobStatus.SUCCEEDED:
        fields["dialogue_entries"] = _entries(2, 1) if entries is None else entries
    return add_job(engine, source_blob_path=None, **fields)


def _ask(engine, jobs, *, announcements=False, **kwargs):
    """What a list does: load the jobs without their transcripts, then ask for their counts."""
    with Session(engine) as session:
        loaded = list(
            session.exec(
                select(SpeechBatchJob)
                .where(SpeechBatchJob.id.in_([j.id for j in jobs]))
                .options(*without_transcripts(raiseload=True))
            ).all()
        )
        order = {j.id: n for n, j in enumerate(jobs)}
        loaded.sort(key=lambda j: order[j.id])
        return review_counts.passages_to_check(session, loaded, announcements=announcements, **kwargs)


def _cache(engine, job) -> dict | None:
    return reload_job(engine, job.id).review_counts


@pytest.fixture
def no_reads(monkeypatch):
    """Any read of a transcript fails the test."""

    def refuse(*_a, **_k):
        raise AssertionError("a transcript was read")

    monkeypatch.setattr(review_counts, "_read_transcript", refuse)


# The count and its cache -----------------------------------------------------------------------------------


def test_a_miss_counts_the_job_and_stores_what_it_was_counted_with(engine):
    job = _job(engine, _entries(3, 2))

    assert _ask(engine, [job]) == {job.id: 3}

    cached = _cache(engine, job)
    assert cached["passages_to_check"] == 3
    assert cached["threshold"] == THRESHOLD
    assert cached["announcements"] is False
    assert cached["basis"] == ""  # a job never updated has no basis to give
    assert datetime.fromisoformat(cached["computed_at"]).tzinfo is not None


def test_a_hit_reads_no_transcript(engine, monkeypatch):
    job = _job(engine, _entries(3, 2))
    assert _ask(engine, [job]) == {job.id: 3}  # the counting call

    monkeypatch.setattr(review_counts, "_read_transcript", lambda *_a, **_k: pytest.fail("a transcript was read"))

    assert _ask(engine, [job]) == {job.id: 3}


def test_a_hit_does_not_touch_the_transcript_column_of_the_jobs_it_was_given(engine):
    job = _job(engine, _entries(1))
    with Session(engine) as session:
        loaded = session.exec(select(SpeechBatchJob).options(*without_transcripts(raiseload=True))).all()
        review_counts.passages_to_check(session, loaded, announcements=False)
        review_counts.passages_to_check(session, loaded, announcements=False)  # raiseload would raise on a read
        assert "dialogue_entries" in sa_inspect(loaded[0]).unloaded
    assert job.id == loaded[0].id


def test_a_repair_writes_the_cache_column_and_nothing_else(engine):
    updated = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
    job = _job(engine, _entries(2), updated_datetime=updated)
    before = reload_job(engine, job.id)

    _ask(engine, [job])

    after = reload_job(engine, job.id)
    assert after.review_counts is not None
    assert after.updated_datetime == before.updated_datetime
    assert after.dialogue_entries == before.dialogue_entries
    assert after.status == before.status
    others = [c.name for c in SpeechBatchJob.__table__.columns if c.name != "review_counts"]
    assert {c: getattr(after, c) for c in others} == {c: getattr(before, c) for c in others}


def test_a_repair_leaves_the_callers_session_and_objects_alone(engine):
    job = _job(engine, _entries(2))
    with Session(engine) as session:
        loaded = session.exec(select(SpeechBatchJob).options(*without_transcripts(raiseload=True))).all()
        review_counts.passages_to_check(session, loaded, announcements=False)
        assert not sa_inspect(
            loaded[0]
        ).expired_attributes  # not committed: nothing was reloaded behind the page's back
        assert not session.dirty
        assert loaded[0].review_counts["passages_to_check"] == 2  # and the object answers the same call again
    assert job.id == loaded[0].id


def test_an_edited_job_is_counted_again_when_its_updated_datetime_moves(engine):
    job = _job(engine, _entries(2), updated_datetime=datetime(2026, 11, 2, 9, 0, tzinfo=UTC))
    assert _ask(engine, [job]) == {job.id: 2}

    with Session(engine) as session:  # what every correction does: new entries and a new updated_datetime
        row = session.get(SpeechBatchJob, job.id)
        row.dialogue_entries = _entries(5)
        row.updated_datetime = datetime(2026, 11, 2, 9, 5, tzinfo=UTC)
        session.add(row)
        session.commit()

    assert _ask(engine, [job]) == {job.id: 5}
    assert _cache(engine, job)["basis"] == reload_job(engine, job.id).updated_datetime.isoformat()


def test_a_changed_threshold_is_counted_again(engine, monkeypatch):
    job = _job(engine, [_passage(confidence=0.7), _passage(confidence=0.5, start=3)])
    assert _ask(engine, [job]) == {job.id: 1}

    monkeypatch.setenv("LOW_CONFIDENCE_THRESHOLD", "0.9")
    get_settings.cache_clear()

    assert _ask(engine, [job]) == {job.id: 2}
    assert _cache(engine, job)["threshold"] == 0.9


def test_a_zero_threshold_is_honoured_not_taken_as_unset(engine, monkeypatch):
    monkeypatch.setenv("LOW_CONFIDENCE_THRESHOLD", "0")
    get_settings.cache_clear()
    job = _job(engine, _entries(3))

    assert review_counts.low_confidence_threshold() == 0.0
    assert _ask(engine, [job]) == {job.id: 0}


def test_a_changed_announcements_flag_is_counted_again(engine):
    entries = stored(
        *waiting_room(3, every=10.0, start=2.0),  # an automated announcement, heard three times, low confidence
        azure_phrase("Please state your name for the record.", 60.0, JUDGE, confidence=0.4),
    )
    entries = [{**e, "confidence": 0.3} for e in entries]
    job = _job(engine, entries)

    off = _ask(engine, [job], announcements=False)
    assert _cache(engine, job)["announcements"] is False
    on = _ask(engine, [job], announcements=True)

    assert off[job.id] > on[job.id]  # on: the announcement counts towards nothing
    assert _cache(engine, job)["announcements"] is True


@pytest.mark.parametrize("announcements", [False, True])
def test_the_count_is_what_the_job_response_says(engine, announcements):
    entries = [
        *stored(*waiting_room(4, every=10.0, start=2.0), azure_phrase("Good morning everyone.", 70.0, JUDGE, 0.3)),
    ]
    entries += [
        _passage("mumbled words", start=100.0, confidence=0.5),
        _passage("clear words", start=110.0, confidence=0.9),
    ]
    entries.append(_passage("corrected one", start=120.0, confidence=0.2, corrected_text="Corrected one."))
    entries.append(_passage("accepted one", start=130.0, confidence=0.2, accepted=True))
    job = _job(engine, entries)

    counted = _ask(engine, [job], announcements=announcements)[job.id]

    with Session(engine) as session:
        response = routes_recording._to_response(session.get(SpeechBatchJob, job.id), announcements=announcements)
    assert counted == response.accuracy.low_confidence_count == len(response.needs_review)
    assert counted > 0


def test_a_succeeded_job_with_no_transcript_has_nothing_to_check(engine):
    job = _job(engine, [])

    assert _ask(engine, [job]) == {job.id: 0}


@pytest.mark.parametrize("status", [JobStatus.PENDING, JobStatus.SUBMITTED, JobStatus.RUNNING, JobStatus.FAILED])
def test_a_job_that_is_not_succeeded_is_not_known(engine, status, no_reads):
    job = _job(engine, status=status)

    assert _ask(engine, [job]) == {job.id: None}
    assert _cache(engine, job) is None


def test_a_job_that_stopped_being_succeeded_since_the_page_was_read_is_not_known(engine):
    job = _job(engine)
    with Session(engine) as session:
        loaded = session.exec(select(SpeechBatchJob).options(*without_transcripts(raiseload=True))).all()
        with Session(engine) as other:
            other_row = other.get(SpeechBatchJob, job.id)
            other_row.status = JobStatus.FAILED
            other.add(other_row)
            other.commit()

        assert review_counts.passages_to_check(session, loaded, announcements=False) == {job.id: None}
    assert _cache(engine, job) is None


def test_a_job_that_is_gone_is_not_known(engine):
    job = _job(engine)
    with Session(engine) as session:
        loaded = session.exec(select(SpeechBatchJob).options(*without_transcripts(raiseload=True))).all()
        with Session(engine) as other:
            other.delete(other.get(SpeechBatchJob, job.id))
            other.commit()

        assert review_counts.passages_to_check(session, loaded, announcements=False) == {job.id: None}


# The budget -----------------------------------------------------------------------------------------------


def test_eleven_stale_jobs_repair_ten_and_the_eleventh_is_not_known_yet(engine):
    jobs = [_job(engine, _entries(n + 1)) for n in range(11)]

    first = _ask(engine, jobs)

    assert review_counts.MAX_REPAIRS == 10
    assert [first[j.id] for j in jobs] == [*range(1, 11), None]
    assert _cache(engine, jobs[10]) is None
    assert all(_cache(engine, j) is not None for j in jobs[:10])

    second = _ask(engine, jobs)  # the next call repairs the rest

    assert [second[j.id] for j in jobs] == list(range(1, 12))


def test_no_repair_is_started_after_the_time_allowed_but_the_first_always_is(engine, monkeypatch):
    jobs = [_job(engine, _entries(n + 1)) for n in range(4)]
    clock = iter([0.0, 1.0, 2.5, 9.0])  # the start, then a reading before each repair after the first
    monkeypatch.setattr(review_counts, "_now", lambda: next(clock))

    result = _ask(engine, jobs, seconds=2.0)

    assert [result[j.id] for j in jobs] == [1, 2, None, None]  # the third finds 2.5 s gone
    assert [_cache(engine, j) is not None for j in jobs] == [True, True, False, False]


def test_a_time_allowance_of_zero_still_repairs_one_job_a_call(engine):
    jobs = [_job(engine, _entries(n + 1)) for n in range(3)]

    first = _ask(engine, jobs, seconds=0.0)
    second = _ask(engine, jobs, seconds=0.0)

    assert [first[j.id] for j in jobs] == [1, None, None]
    assert [second[j.id] for j in jobs] == [1, 2, None]


def test_a_job_that_is_current_does_not_use_the_budget(engine):
    current = [_job(engine, _entries(n + 1)) for n in range(3)]
    _ask(engine, current)
    stale = [_job(engine, _entries(7)) for _ in range(2)]

    result = _ask(engine, [*current, *stale], budget=2)

    assert [result[j.id] for j in [*current, *stale]] == [1, 2, 3, 7, 7]


def test_a_budget_of_zero_answers_only_from_the_cache(engine, no_reads):
    job = _job(engine, _entries(2))

    assert _ask(engine, [job], budget=0) == {job.id: None}


# A write guarded by the basis ----------------------------------------------------------------------------


def test_a_count_is_not_stored_over_a_job_edited_since_it_was_read(engine):
    old = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
    job = _job(engine, _entries(2), updated_datetime=old)
    with Session(engine) as session:
        with Session(engine) as other:  # an edit lands after the count was read
            row = other.get(SpeechBatchJob, job.id)
            row.updated_datetime = old + timedelta(minutes=1)
            other.add(row)
            other.commit()

        review_counts._write(session, job.id, old.replace(tzinfo=None), {"passages_to_check": 99})

    assert _cache(engine, job) is None  # the next call counts the edited transcript


# is_current -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cached",
    [
        None,
        [],
        "3",
        {},
        {"passages_to_check": "3", "threshold": THRESHOLD, "announcements": False, "basis": "b"},
        {"passages_to_check": True, "threshold": THRESHOLD, "announcements": False, "basis": "b"},
        {"passages_to_check": 3, "announcements": False, "basis": "b"},
        {"passages_to_check": 3, "threshold": THRESHOLD, "basis": "b"},
        {"passages_to_check": 3, "threshold": THRESHOLD, "announcements": 0, "basis": "b"},
        {"passages_to_check": 3, "threshold": THRESHOLD, "announcements": False},
    ],
)
def test_a_malformed_cache_is_not_current(cached):
    assert not review_counts.is_current(cached, threshold=THRESHOLD, announcements=False, basis="b")


def test_a_cache_is_current_only_for_its_own_inputs():
    cached = {"passages_to_check": 0, "threshold": THRESHOLD, "announcements": False, "basis": "b"}

    assert review_counts.is_current(cached, threshold=THRESHOLD, announcements=False, basis="b")
    assert not review_counts.is_current(cached, threshold=0.7, announcements=False, basis="b")
    assert not review_counts.is_current(cached, threshold=THRESHOLD, announcements=True, basis="b")
    assert not review_counts.is_current(cached, threshold=THRESHOLD, announcements=False, basis="c")


# The corrections the page makes move the count on the next call -------------------------------------


@pytest.fixture
def client(engine, monkeypatch):
    install_memory_blob_storage(monkeypatch)
    app = create_app()
    user = AuthenticatedUser(
        db_user=User(id=USER_ID, azure_user_id="oid", email="judge@example.test", role="Judge", name="Ivy Judge"),
        ctx=Context("IAC", "Judge"),
    )
    app.dependency_overrides[get_current_user] = lambda: user

    def session():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[routes_recording._announcements_on] = lambda: False
    return TestClient(app, raise_server_exceptions=False)


def _edit_job(engine):
    from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID

    entries = _entries(3, 1)
    return _job(engine, entries, jurisdiction_id=IAC_JURISDICTION_ID), entries


def test_a_correction_changes_the_count_on_the_next_call(client, engine):
    job, entries = _edit_job(engine)
    assert _ask(engine, [job]) == {job.id: 3}

    response = client.patch(f"/api/v1/jobs/{job.id}/segments/{entries[0]['id']}", json={"corrected_text": "Fixed."})

    assert response.status_code == 200, response.text
    assert _ask(engine, [job]) == {job.id: 2}
    assert response.json()["accuracy"]["low_confidence_count"] == 2


def test_accepting_a_passage_lowers_the_count(client, engine):
    job, entries = _edit_job(engine)
    assert _ask(engine, [job]) == {job.id: 3}

    response = client.post(f"/api/v1/jobs/{job.id}/segments/{entries[1]['id']}/accept", json={})

    assert response.status_code == 200, response.text
    assert _ask(engine, [job]) == {job.id: 2}


def test_a_merge_a_rename_and_an_accept_each_keep_the_count_true(client, engine):
    """Whatever the page does goes through ``_save_entries``, so the count after each step is the page's own."""
    job, entries = _edit_job(engine)
    for entry in entries:  # words, so a word range can be corrected
        entry["words"] = [{"text": "passage", "start_time": 0, "end_time": 1, "confidence": entry["confidence"]}]
    with Session(engine) as session:
        row = session.get(SpeechBatchJob, job.id)
        row.dialogue_entries = entries
        session.add(row)
        session.commit()
    ids = [e["id"] for e in entries]

    def page_count():
        with Session(engine) as session:
            return routes_recording._to_response(
                session.get(SpeechBatchJob, job.id), announcements=False
            ).accuracy.low_confidence_count

    steps = [
        ("post", f"/api/v1/jobs/{job.id}/segments/{ids[0]}/merge-next", {}),
        ("patch", f"/api/v1/jobs/{job.id}/segments/{ids[2]}/speaker", {"speaker": "Clerk"}),
        ("post", f"/api/v1/jobs/{job.id}/segments/{ids[2]}/accept", {}),
    ]
    for method, path, body in steps:
        response = getattr(client, method)(path, json=body)
        assert response.status_code == 200, (path, response.text)
        assert _ask(engine, [job]) == {job.id: page_count()}


# The warm command ------------------------------------------------------------------------------------------


def _warm(engine, *argv, announcements=False):
    with Session(engine) as session:
        return review_counts.run(["warm", *argv], session, announcements_default=announcements)


def test_warm_fills_the_cache_of_succeeded_jobs_with_none_or_a_stale_one(engine):
    fresh = _job(engine, _entries(1))
    _ask(engine, [fresh])
    missing = _job(engine, _entries(2))
    stale = _job(engine, _entries(3))
    _ask(engine, [stale])
    with Session(engine) as session:  # edited since: the basis moved
        row = session.get(SpeechBatchJob, stale.id)
        row.dialogue_entries = _entries(4)
        row.updated_datetime = datetime(2026, 11, 3, tzinfo=UTC)
        session.add(row)
        session.commit()
    pending = _job(engine, status=JobStatus.PENDING)
    failed = _job(engine, status=JobStatus.FAILED)
    computed_at = _cache(engine, fresh)["computed_at"]

    report = json.loads(_warm(engine, "--json"))

    assert report == {
        "dry_run": False,
        "succeeded_jobs": 3,
        "current": 1,
        "to_repair": 2,
        "repaired": 2,
        "transcript_bytes": report["transcript_bytes"],
        "limit_reached": False,
    }
    assert report["transcript_bytes"] > 0
    assert _cache(engine, missing)["passages_to_check"] == 2
    assert _cache(engine, stale)["passages_to_check"] == 4
    assert _cache(engine, fresh)["computed_at"] == computed_at  # a current count is not rewritten
    assert _cache(engine, pending) is None
    assert _cache(engine, failed) is None
    assert _ask(engine, [fresh, missing, stale]) == {fresh.id: 1, missing.id: 2, stale.id: 4}


def test_a_dry_run_counts_the_jobs_and_the_bytes_and_writes_nothing(engine):
    jobs = [_job(engine, _entries(2)) for _ in range(3)]
    expected_bytes = sum(len(json.dumps(reload_job(engine, j.id).dialogue_entries)) for j in jobs)

    report = json.loads(_warm(engine, "--dry-run", "--json"))

    assert report["dry_run"] is True
    assert (report["succeeded_jobs"], report["to_repair"], report["repaired"]) == (3, 3, 0)
    assert abs(report["transcript_bytes"] - expected_bytes) < expected_bytes * 0.2  # JSON text, spacing aside
    assert all(_cache(engine, j) is None for j in jobs)
    assert "Dry run: nothing was written." in _warm(engine, "--dry-run")


def test_warm_stops_at_its_limit_and_the_next_run_does_the_rest(engine):
    jobs = [_job(engine, _entries(1)) for _ in range(5)]

    first = json.loads(_warm(engine, "--limit", "2", "--json"))

    assert (first["repaired"], first["limit_reached"]) == (2, True)
    assert sum(_cache(engine, j) is not None for j in jobs) == 2
    second = json.loads(_warm(engine, "--json"))
    assert (second["current"], second["repaired"], second["limit_reached"]) == (2, 3, False)


def test_warm_reads_one_transcript_at_a_time(engine, monkeypatch):
    jobs = [_job(engine, _entries(1)) for _ in range(4)]
    reads = []
    real = review_counts._read_transcript
    monkeypatch.setattr(
        review_counts, "_read_transcript", lambda session, job_id: reads.append(job_id) or real(session, job_id)
    )

    _warm(engine)

    assert sorted(reads) == sorted(j.id for j in jobs)  # each job's column read once, on its own


def test_warm_counts_with_the_announcements_flag_it_is_given(engine, monkeypatch):
    job = _job(engine, _entries(1))
    monkeypatch.setattr(feature_flags, "is_transcript_announcements_enabled", lambda: True)

    _warm(engine, announcements=None)  # no default given: the flag decides

    assert _cache(engine, job)["announcements"] is True
    _warm(engine, "--no-announcements")
    assert _cache(engine, job)["announcements"] is False


def test_warm_refuses_a_limit_below_one(engine):
    with pytest.raises(SystemExit):
        _warm(engine, "--limit", "0")


def test_warm_on_an_empty_table_says_so(engine):
    assert "Succeeded jobs looked at: 0" in _warm(engine)

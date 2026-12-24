"""The hearing summary on a real PostgreSQL (TEST_POSTGRES_URL, a throwaway database; skipped without one).

What SQLite cannot show: the page is a ``UNION ALL`` of hearings and jobs (``timestamptz`` columns) and dictations
(naive ``timestamp`` columns), and the created range compares those columns with a bound moment. On Postgres a naive
column read as a ``timestamptz`` (the union's type, a comparison with an aware value) goes through the session's
``TimeZone``, so the order and the range depended on the server's setting. The page must not: every test runs the same
requests under a UTC session and under sessions far from London on both sides, and expects one answer.

The rows are made up and sit close to London midnight (a late-evening UTC time is the next London day in summer). The IAC is the jurisdiction the migrations create.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from transcribe_api.domain import hearing_summary
from transcribe_api.domain.hearing_summary import SummaryQuery
from transcribe_api.domain.models_dictation import Transcription
from transcribe_api.domain.models_recording import Hearing, JobStatus, SpeechBatchJob, User

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="needs TEST_POSTGRES_URL (a throwaway Postgres)"
)

USER = UUID("00000000-0000-4000-8000-0000000000a1")
ZONES = ["UTC", "America/Los_Angeles", "Pacific/Auckland"]


def _utc(*moment: int) -> datetime:
    return datetime(*moment, tzinfo=UTC)


def _naive(*moment: int) -> datetime:
    return datetime(*moment)


@pytest.fixture
def rows(fresh_postgres) -> dict[str, UUID]:
    """Two hearings and more, a job from before hearings and two dictations, by name."""
    ids = {name: uuid4() for name in ["A", "B", "E", "L", "D1", "D2"]}
    # A's id sorts before B's: in a session west of London A's first day is 1 July, B's own date, and the tie is
    # then broken by the id (the date sort of the unfixed query came out A, B instead of B, A).
    ids["A"], ids["B"] = UUID(int=1), UUID(int=2)
    with Session(fresh_postgres) as session:
        session.add(User(id=USER, email="judge@example.test", azure_user_id="oid-judge"))
        session.commit()
        common = {"user_id": USER, "jurisdiction_id": IAC_JURISDICTION_ID}
        session.add_all(
            [
                # A: a day recorded at 23:30 UTC on 1 July, which is 00:30 on 2 July in London.
                Hearing(
                    id=ids["A"],
                    metadata_={"case_reference": "PA/00001/2026"},
                    reference_key="b1",
                    created_datetime=_utc(2026, 7, 1, 23, 30),
                    updated_datetime=_utc(2026, 7, 1, 23, 30),
                    last_activity_at=_utc(2026, 7, 10, 12, 0),
                    **common,
                ),
                # B: a date of its own (1 July) and a reference only in the JSONB metadata (no key), with LIKE wildcards in it.
                Hearing(
                    id=ids["B"],
                    metadata_={"case_reference": "AB_C%1"},
                    hearing_date=date(2026, 7, 1),
                    created_datetime=_utc(2026, 7, 5, 10, 0),
                    updated_datetime=_utc(2026, 7, 5, 10, 0),
                    last_activity_at=_utc(2026, 7, 6, 10, 0),
                    **common,
                ),
                # E: what "ab_c%" would match if its wildcards were not taken literally.
                Hearing(
                    id=ids["E"],
                    metadata_={"case_reference": "ABXCY1"},
                    created_datetime=_utc(2026, 7, 6, 12, 0),
                    updated_datetime=_utc(2026, 7, 6, 12, 0),
                    last_activity_at=_utc(2026, 7, 2, 12, 0),
                    **common,
                ),
            ]
        )
        session.commit()
        session.add_all(
            [
                SpeechBatchJob(
                    audio_url="https://client.example/a.wav",
                    status=JobStatus.SUCCEEDED,
                    hearing_id=ids["A"],
                    created_datetime=_utc(2026, 7, 1, 23, 30),
                    updated_datetime=_utc(2026, 7, 1, 23, 40),
                    **common,
                ),
                # L: a job from before hearings: its own hearing, its date the London date it was made.
                SpeechBatchJob(
                    id=ids["L"],
                    audio_url="https://client.example/l.wav",
                    status=JobStatus.SUCCEEDED,
                    metadata_={"case_reference": "LEG/1/2026"},
                    created_datetime=_utc(2026, 7, 3, 23, 30),
                    updated_datetime=_utc(2026, 7, 8, 12, 0),
                    **common,
                ),
                # Dictations: naive columns holding UTC.
                Transcription(
                    id=ids["D1"],
                    title="Decision: PA/00003/2026",
                    reference_key="c3",
                    created_datetime=_naive(2026, 7, 5, 8, 0),
                    updated_datetime=_naive(2026, 7, 6, 8, 0),
                    **common,
                ),
                Transcription(
                    id=ids["D2"],
                    title="Decision: PA/00004/2026",
                    created_datetime=_naive(2026, 7, 4, 22, 30),
                    updated_datetime=_naive(2026, 7, 4, 22, 30),
                    **common,
                ),
            ]
        )
        session.commit()
    return ids


def _page(url: str, zone: str, **query) -> list[UUID]:
    engine = create_engine(url, connect_args={"options": f"-c timezone={zone}"})
    try:
        with Session(engine) as session:
            assert session.execute(text("SHOW timezone")).scalar_one() == zone
            page = hearing_summary.hearing_summary(
                session,
                USER,
                IAC_JURISDICTION_ID,
                SummaryQuery(**query),
                dictation_enabled=True,
                recordings_enabled=True,
                announcements=False,
                repair_budget=0,
                now=_utc(2026, 7, 20, 12, 0),
            )
            assert page.total == len(page.items) or query.get("limit")
            return [item.id if isinstance(item.id, UUID) else UUID(str(item.id)) for item in page.items]
    finally:
        engine.dispose()


def _same_everywhere(rows, expected: list[str], **query) -> None:
    url = os.environ["TEST_POSTGRES_URL"]
    want = [rows[name] for name in expected]
    for zone in ZONES:
        assert _page(url, zone, **query) == want, f"session time zone {zone}, {query}"


def test_every_sort_gives_the_same_order_whatever_the_session_time_zone(rows):
    # Activity: the dictations' naive times are UTC (D1 at 08:00 on 6 July is before B's 10:00, in every zone).
    _same_everywhere(rows, ["A", "L", "B", "D1", "D2", "E"], sort="activity", direction="desc")
    _same_everywhere(rows, ["E", "D2", "D1", "B", "L", "A"], sort="activity", direction="asc")
    # Created: D1 at 08:00 on 5 July is before B at 10:00.
    _same_everywhere(rows, ["E", "B", "D1", "D2", "L", "A"], sort="created", direction="desc")
    _same_everywhere(rows, ["A", "L", "D2", "D1", "B", "E"], sort="created", direction="asc")
    # Reference: the shown key, else the reference stored in the metadata; rows with none (D2) come last.
    _same_everywhere(rows, ["B", "E", "A", "D1", "L", "D2"], sort="reference", direction="asc")
    _same_everywhere(rows, ["L", "D1", "A", "E", "B", "D2"], sort="reference", direction="desc")


def test_the_date_sort_uses_the_london_date_of_a_day_whatever_the_session_time_zone(rows):
    # A's day was recorded at 23:30 UTC on 1 July: 2 July in London, 1 July in Los Angeles. L: 4 July in London (3 July
    # in Los Angeles). B has a date of its own (1 July). E, D1 and D2 have none and come last (by id).
    last_asc = sorted([rows["E"], rows["D1"], rows["D2"]])
    url = os.environ["TEST_POSTGRES_URL"]
    for zone in ZONES:
        asc = _page(url, zone, sort="hearing_date", direction="asc")
        assert asc[:3] == [rows["B"], rows["A"], rows["L"]], zone
        assert asc[3:] == last_asc, zone
        desc = _page(url, zone, sort="hearing_date", direction="desc")
        assert desc[:3] == [rows["L"], rows["A"], rows["B"]], zone
        assert desc[3:] == sorted(last_asc, reverse=True), zone


def test_a_created_range_is_london_dates_whatever_the_session_time_zone(rows):
    _same_everywhere(rows, ["A"], created_from=date(2026, 7, 2), created_to=date(2026, 7, 2), sort="created")
    # 4 July in London: L at 00:30, D2 at 23:30.
    _same_everywhere(
        rows, ["D2", "L"], created_from=date(2026, 7, 4), created_to=date(2026, 7, 4), sort="created", direction="desc"
    )
    _same_everywhere(rows, ["E", "B", "D1"], created_from=date(2026, 7, 5), sort="created", direction="desc")
    _same_everywhere(
        rows, ["B", "D1"], created_from=date(2026, 7, 5), created_to=date(2026, 7, 5), sort="created", direction="desc"
    )
    _same_everywhere(rows, ["A", "L", "D2"], created_to=date(2026, 7, 4), sort="created", direction="asc")
    # A range that excludes dictation: kind and range together.
    _same_everywhere(rows, ["L"], kind="hearing", created_from=date(2026, 7, 4), created_to=date(2026, 7, 4))


def test_a_search_reads_the_json_reference_and_takes_like_wildcards_literally(rows):
    # The reference of B exists only in the metadata (JSONB); "_" and "%" are not wildcards, so E is not found.
    _same_everywhere(rows, ["B"], q="ab_c%")
    _same_everywhere(rows, ["B"], q="AB_C%1")
    # A key (punctuation and case ignored), a job from before hearings by its stored reference, a dictation's title.
    _same_everywhere(rows, ["D1"], q="C3")
    _same_everywhere(rows, ["L"], q="leg/1")
    _same_everywhere(rows, ["D1", "D2"], q="decision: pa", sort="created", direction="desc")
    _same_everywhere(rows, [], q="nothing-like-this")


def test_the_union_has_one_type_for_each_column_in_every_branch(rows, fresh_postgres):
    """``activity`` and ``created`` are timestamptz and ``hdate`` a date in the union whichever branches are in it (a naive
    column in one branch would make the union's type, and so the order, depend on the session's time zone)."""
    from sqlalchemy import Text, func, union_all
    from sqlalchemy import select as sa_select

    for kind in (None, "hearing", "dictation"):
        branches = hearing_summary._branches(
            USER,
            IAC_JURISDICTION_ID,
            SummaryQuery(sort="hearing_date", kind=kind),
            dictation_enabled=True,
            recordings_enabled=True,
            showable_ids=[],
            now=_utc(2026, 7, 20, 12, 0),
        )
        union = union_all(*branches).subquery("u")
        with Session(fresh_postgres) as session:
            types = session.execute(
                sa_select(
                    func.pg_typeof(union.c.activity).cast(Text),
                    func.pg_typeof(union.c.created).cast(Text),
                    func.pg_typeof(union.c.ref).cast(Text),
                    func.pg_typeof(union.c.hdate).cast(Text),
                ).limit(1)
            ).first()
        assert types is None or tuple(types) == ("timestamp with time zone", "timestamp with time zone", "text", "date")

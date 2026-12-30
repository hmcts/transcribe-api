"""The hearing summary (DIAAT-549b, DIAAT-548, DIAAT-552, DIAAT-556, D29): one list of a judge's hearings and dictations.

``GET /api/hearing-summary`` (``api/routes_hearing_records.py``) answers from here. One list, **separate rows** (D20: no
merge by case number): a *hearing* row for each ``hearing`` of the caller in the jurisdiction (with or without days,
durable or not) and for each recording job with no ``hearing_id`` (a one-day hearing from before hearings, whose id is
the job's, P-5), and a *dictation* row for each submitted dictation (``Transcription``) with no hearing. A dictation a
judge has linked to a hearing is folded into that hearing's row (``dictation_ids``, ``decision``).

Every row carries what the list, Today and the header badge show, so the web makes no request per row: the recording
(state, days, failed days, progress, duration, passages to check), the notes counts, the decision state and the one
status of ``hearing_status.status_of`` (D3).

**How a page is made.** The page is chosen in SQL: a ``UNION ALL`` of the three sources (key and sort columns only),
the filters inside each branch, ``ORDER BY`` and ``LIMIT``/``OFFSET`` over the union, and ``total`` counted over the
same filtered union. The page (at most 100 rows) is then filled in with a **fixed number of queries, not one per row**:
the hearings, the days of all of them (``without_transcripts(raiseload=True)``: a read of a transcript raises), the
part counts, the workspaces (the key and the three stored counts, never ``transcript`` or ``form_data``), the dictations
and their ``Done`` tags, the template names and the passages to check (``review_counts``, budgeted: the only place a
transcript is read, one job at a time, a few per call). A cold cache answers ``passages_to_check`` ``None`` for the jobs
past the budget, which is never "Needs review".

**What differs on purpose from the live roll-up.** ``recording.state`` is decided by the day counts: ``failed`` when every
day failed, ``partial`` when one failed and another did not, ``processing`` when none failed and any is still going,
else ``ready``. ``hearings.hearing_status`` (still used by the match suggestions) says ``processing`` whenever any day is
processing even if another failed; D3 puts a current failure before Transcribing, so the failed day stays visible
(``days_failed``, ``failed_day_ids``) and the status is ``attention``.

**Dictation rows** are shown only if the live dictation list shows them (``is_transcription_showable``, the one rule), and
**not at all while ``dictation_enabled`` is off** (R4, DIAAT-388): the summary is not a way round what ``GET
/transcriptions-metadata`` refuses.

**The recording area follows the jurisdiction's ``hearing_recordings`` switch** (BD-backend-17-gate-1, the same switch that
makes ``/api/v1`` answer 404). While it is off for the active jurisdiction the summary leaves out every hearing that has a
recording day (whatever the day's state, a failed one included) and every recording job from before hearings; a hearing
made without a recording (New hearing, which needs only ``hearing_records``) is still a row, and no day is read.

``python -m transcribe_api.domain.hearing_summary report [--json]`` counts the items per status as the summary would
return them, for the person who signs off the mapping (read-only, counts only).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import Date, DateTime, Text, and_, cast, exists, false, func, literal_column, null, or_, union_all
from sqlalchemy import select as sa_select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.expression import FunctionElement
from sqlmodel import Session, col, select

from transcribe_api.domain import decisions, hearings, interface_dictation, job_progress, review_counts
from transcribe_api.domain.hearing_status import (
    DONE_TAG,
    STATUS_LABELS,
    STATUSES,
    DecisionState,
    DictationState,
    inputs_of,
    status_of,
)
from transcribe_api.domain.interface_recording import without_transcripts
from transcribe_api.domain.models_dictation import (
    Jurisdiction,
    JurisdictionTemplate,
    Tag,
    Transcription,
    TranscriptionTagAssociation,
)
from transcribe_api.domain.models_recording import Hearing, HearingWorkspace, JobStatus, SpeechBatchJob

Kind = Literal["hearing", "dictation"]
Sort = Literal["activity", "created", "reference", "hearing_date"]
Direction = Literal["asc", "desc"]
RecordingState = Literal["none", "processing", "ready", "failed", "partial"]

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_QUERY_LENGTH = 200

# The branches of the union: which table a key is of.
_STORED = "hearing"
_LEGACY = "legacy"
_DICTATION = "dictation"


def party_names_visible(jurisdiction_id: UUID) -> bool:
    """Whether the parties' names may be shown in this jurisdiction (D12). Always true: the redaction is not built.
    This is where it will cut in: ``case_reference`` is left out of a row and ``q`` stops matching a reference when it
    answers False."""
    return True


# --- what goes out -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TemplateView:
    id: UUID | None
    name: str | None


@dataclass(frozen=True)
class RecordingView:
    state: RecordingState = "none"
    days: int = 0
    days_complete: int = 0
    days_failed: int = 0
    days_processing: int = 0
    failed_day_ids: list[UUID] = field(default_factory=list)
    progress_percent: int | None = None
    duration_seconds: float | None = None
    passages_to_check: int | None = None


@dataclass(frozen=True)
class NotesView:
    words: int
    sections: int


@dataclass(frozen=True)
class DecisionView:
    state: DecisionState = "none"
    missing: int | None = None
    source: Literal["decision", "dictation"] | None = None
    # A stored decision with an issued version, also after a reopen (DIAAT-542): a delete warns that it goes too.
    has_issued_version: bool = False


@dataclass(frozen=True)
class SummaryItem:
    id: UUID
    kind: Kind
    case_reference: str | None
    created_at: str | None
    updated_at: str | None
    last_activity_at: str | None
    hearing_date: str | None
    template: TemplateView | None
    recording: RecordingView
    notes: NotesView | None
    decision: DecisionView
    dictation_ids: list[UUID]
    status: str
    status_label: str


@dataclass(frozen=True)
class SummaryQuery:
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    kind: Kind | None = None
    q: str | None = None
    created_from: date | None = None
    created_to: date | None = None
    sort: Sort = "activity"
    direction: Direction = "desc"


@dataclass(frozen=True)
class SummaryPage:
    items: list[SummaryItem]
    total: int


# --- the page: which rows, in SQL --------------------------------------------------------------------------------


def _london_start(day: date) -> datetime:
    """The start of a London day as an aware UTC moment (compared with ``timestamptz`` values, so on Postgres the
    answer does not depend on the session's ``TimeZone``)."""
    return datetime.combine(day, time.min, tzinfo=hearings.LONDON).astimezone(UTC)


class _AsUtcMoment(FunctionElement):
    """A ``timestamp`` (naive) column read as the UTC moment it holds, typed ``timestamptz``. The dictation's columns
    are naive UTC; the hearing's and the job's are ``timestamptz``. Left alone, ``UNION ALL`` of the two kinds and a
    comparison of a naive column with an aware value both go through the session's ``TimeZone`` on Postgres. On
    SQLite (the unit tests) a value is the same string either way, so the expression is the column itself."""

    type = DateTime(timezone=True)
    inherit_cache = True
    name = "as_utc_moment"


@compiles(_AsUtcMoment)
def _as_utc_moment_default(element, compiler, **kw):
    return compiler.process(element.clauses.clauses[0], **kw)


@compiles(_AsUtcMoment, "postgresql")
def _as_utc_moment_postgresql(element, compiler, **kw):
    return f"timezone('UTC', {compiler.process(element.clauses.clauses[0], **kw)})"


class _LondonDate(FunctionElement):
    """The London calendar date of a ``timestamptz`` (what ``hearings.london_date`` is for a loaded job): a plain
    ``CAST(... AS DATE)`` on Postgres would be the date in the session's ``TimeZone``."""

    type = Date()
    inherit_cache = True
    name = "london_date"


@compiles(_LondonDate)
def _london_date_default(element, compiler, **kw):
    return f"CAST({compiler.process(element.clauses.clauses[0], **kw)} AS DATE)"


@compiles(_LondonDate, "postgresql")
def _london_date_postgresql(element, compiler, **kw):
    return f"CAST(timezone('Europe/London', {compiler.process(element.clauses.clauses[0], **kw)}) AS DATE)"


def _created_range(query: SummaryQuery, created):
    """Created dates are London dates, both ends inclusive. ``created`` is a ``timestamptz`` expression."""
    conditions = []
    if query.created_from is not None:
        conditions.append(created >= _london_start(query.created_from))
    if query.created_to is not None:
        conditions.append(created < _london_start(query.created_to + timedelta(days=1)))
    return conditions


def _contains(expression, text: str):
    """Case-insensitive "contains", with ``%`` and ``_`` in the text taken literally."""
    return func.lower(expression).contains(text.lower(), autoescape=True)


def _stored_reference(metadata_column):
    return metadata_column["case_reference"].as_string()


def _search(query: SummaryQuery, *, key_column, stored_text, visible: bool):
    """``q`` matches the normalised key (``reference_key LIKE '%' || normalise(q) || '%'``) or contains the stored
    reference or title, ignoring case. Nothing matches when the parties' names are hidden (D12)."""
    if not query.q:
        return []
    if not visible:
        return [false()]
    alternatives = []
    key = hearings.normalise_reference(query.q)
    if key and key_column is not None:
        alternatives.append(key_column.contains(key, autoescape=True))
    if stored_text is not None:
        alternatives.append(_contains(stored_text, query.q.strip()))
    return [or_(*alternatives)] if alternatives else [false()]


def _first_day_date():
    """The date of a hearing's first day, as a correlated subquery (only built when a sort needs it)."""
    day = func.coalesce(SpeechBatchJob.hearing_date, _LondonDate(SpeechBatchJob.created_datetime))
    return (
        sa_select(func.min(day))
        .where(col(SpeechBatchJob.hearing_id) == col(Hearing.id))
        .correlate(Hearing)
        .scalar_subquery()
    )


def _branches(
    user_id: UUID,
    jurisdiction_id: UUID,
    query: SummaryQuery,
    *,
    dictation_enabled: bool,
    recordings_enabled: bool,
    showable_ids: Sequence[UUID],
    now: datetime,
):
    """The select of each source: ``id``, ``src``, ``activity``, ``created``, ``ref`` (the sort text) and ``hdate``. Only the
    columns a sort needs are real; the others are NULL, so a plain request reads no JSON and no subquery."""
    visible = party_names_visible(jurisdiction_id)
    by_reference = query.sort == "reference"
    by_date = query.sort == "hearing_date"
    no_date = cast(null(), Date)
    no_text = cast(null(), Text)
    branches = []

    if query.kind != "dictation":
        # With recordings off a hearing that has a day (a recording of any state, or a job from before hearings that
        # was since stored: ``hearings._in_hearing``) is not a row; one made without a recording is.
        no_recording = (
            []
            if recordings_enabled
            else [
                ~exists().where(
                    or_(
                        col(SpeechBatchJob.hearing_id) == col(Hearing.id),
                        and_(col(SpeechBatchJob.id) == col(Hearing.id), col(SpeechBatchJob.hearing_id).is_(None)),
                    )
                )
            ]
        )
        h_reference = func.coalesce(Hearing.reference_key, func.lower(_stored_reference(Hearing.metadata_)))
        branches.append(
            sa_select(
                col(Hearing.id).label("id"),
                literal_column(f"'{_STORED}'").label("src"),
                func.coalesce(Hearing.last_activity_at, Hearing.updated_datetime, Hearing.created_datetime).label(
                    "activity"
                ),
                col(Hearing.created_datetime).label("created"),
                (cast(h_reference, Text) if by_reference else no_text).label("ref"),
                (func.coalesce(Hearing.hearing_date, _first_day_date()) if by_date else no_date).label("hdate"),
            ).where(
                col(Hearing.user_id) == user_id,
                col(Hearing.jurisdiction_id) == jurisdiction_id,
                *no_recording,
                *_created_range(query, col(Hearing.created_datetime)),
                *_search(
                    query,
                    key_column=col(Hearing.reference_key),
                    stored_text=_stored_reference(Hearing.metadata_),
                    visible=visible,
                ),
            )
        )
        j_stored = _stored_reference(SpeechBatchJob.metadata_)
        if recordings_enabled:  # a job from before hearings is a recording
            branches.append(
                sa_select(
                    col(SpeechBatchJob.id).label("id"),
                    literal_column(f"'{_LEGACY}'").label("src"),
                    func.coalesce(SpeechBatchJob.updated_datetime, SpeechBatchJob.created_datetime).label("activity"),
                    col(SpeechBatchJob.created_datetime).label("created"),
                    (cast(func.lower(j_stored), Text) if by_reference else no_text).label("ref"),
                    (
                        func.coalesce(SpeechBatchJob.hearing_date, _LondonDate(SpeechBatchJob.created_datetime))
                        if by_date
                        else no_date
                    ).label("hdate"),
                ).where(
                    col(SpeechBatchJob.user_id) == user_id,
                    col(SpeechBatchJob.jurisdiction_id) == jurisdiction_id,
                    col(SpeechBatchJob.hearing_id).is_(None),
                    *_created_range(query, col(SpeechBatchJob.created_datetime)),
                    *_search(query, key_column=None, stored_text=j_stored, visible=visible),
                )
            )

    if query.kind != "hearing" and dictation_enabled:
        cutoff = now.replace(tzinfo=None) - timedelta(seconds=interface_dictation.SHOWABLE_AFTER_SECONDS)
        branches.append(
            sa_select(
                col(Transcription.id).label("id"),
                literal_column(f"'{_DICTATION}'").label("src"),
                _AsUtcMoment(func.coalesce(Transcription.updated_datetime, Transcription.created_datetime)).label(
                    "activity"
                ),
                _AsUtcMoment(col(Transcription.created_datetime)).label("created"),
                (cast(col(Transcription.reference_key), Text) if by_reference else no_text).label("ref"),
                no_date.label("hdate"),
            ).where(
                col(Transcription.user_id) == user_id,
                col(Transcription.jurisdiction_id) == jurisdiction_id,
                col(Transcription.hearing_id).is_(None),
                # Showable: older than the safety net (so showable whatever it holds), or one the rule says is.
                or_(col(Transcription.created_datetime) < cutoff, col(Transcription.id).in_(list(showable_ids))),
                *_created_range(query, _AsUtcMoment(col(Transcription.created_datetime))),
                *_search(
                    query,
                    key_column=col(Transcription.reference_key),
                    stored_text=col(Transcription.title),
                    visible=visible,
                ),
            )
        )
    return branches


def _recent_showable(session: Session, user_id: UUID, jurisdiction_id: UUID, now: datetime) -> list[UUID]:
    """The ids of the caller's unlinked submissions younger than the safety net that the one rule says are showable.
    Few (a submission is that young for five minutes), so each is loaded as the live list loads it."""
    cutoff = now.replace(tzinfo=None) - timedelta(seconds=interface_dictation.SHOWABLE_AFTER_SECONDS)
    recent = session.exec(
        select(Transcription)
        .where(
            col(Transcription.user_id) == user_id,
            col(Transcription.jurisdiction_id) == jurisdiction_id,
            col(Transcription.hearing_id).is_(None),
            col(Transcription.created_datetime) >= cutoff,
        )
        .options(
            selectinload(Transcription.minute_versions),  # type: ignore[arg-type]
            selectinload(Transcription.transcription_jobs),  # type: ignore[arg-type]
        )
    ).all()
    return [t.id for t in recent if interface_dictation.is_transcription_showable(t, now)]


def _page_keys(
    session: Session,
    user_id: UUID,
    jurisdiction_id: UUID,
    query: SummaryQuery,
    *,
    dictation_enabled: bool,
    recordings_enabled: bool,
    now: datetime,
) -> tuple[list[tuple[UUID, str]], int]:
    showable = (
        _recent_showable(session, user_id, jurisdiction_id, now)
        if dictation_enabled and query.kind != "hearing"
        else []
    )
    branches = _branches(
        user_id,
        jurisdiction_id,
        query,
        dictation_enabled=dictation_enabled,
        recordings_enabled=recordings_enabled,
        showable_ids=showable,
        now=now,
    )
    if not branches:
        return [], 0
    union = union_all(*branches).subquery("summary_items")
    total = session.execute(sa_select(func.count()).select_from(union)).scalar_one()
    sort_column = {
        "activity": union.c.activity,
        "created": union.c.created,
        "reference": union.c.ref,
        "hearing_date": union.c.hdate,
    }[query.sort]
    descending = query.direction == "desc"
    order = []
    if query.sort in ("reference", "hearing_date"):
        order.append(sort_column.is_(None))  # rows with nothing to sort by come last, in either direction
    order.append(sort_column.desc() if descending else sort_column.asc())
    order.append(union.c.id.desc() if descending else union.c.id.asc())
    rows = session.execute(
        sa_select(union.c.id, union.c.src).order_by(*order).limit(query.limit).offset(query.offset)
    ).all()
    return [(_uuid(row.id), row.src) for row in rows], total


def _uuid(value) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


# --- the page: the rows, a fixed number of queries ---------------------------------------------------------------


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return (moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment).isoformat()


def title_parts(title: object) -> tuple[str | None, str | None]:
    """A dictation's title is ``"{template name}: {first text answer}"``: the template's name and the case
    reference. A title with no ``": "`` is the template's name alone."""
    if not isinstance(title, str) or not title.strip():
        return None, None
    if ": " not in title:
        return title.strip(), None
    name, reference = title.split(": ", 1)
    return name.strip() or None, reference.strip() or None


def recording_state(total: int, complete: int, failed: int, processing: int) -> RecordingState:
    """First that applies: ``none`` with no day; ``failed`` if every day failed; ``partial`` if at least one failed and any
    other is complete or still processing; ``processing`` if any day is going (and none failed); else ``ready``."""
    if total == 0:
        return "none"
    if failed == total:
        return "failed"
    if failed:
        return "partial"
    if processing:
        return "processing"
    return "ready"


def _progress_percent(days: list[SpeechBatchJob], parts: dict[UUID, job_progress.PartCounts]) -> int | None:
    """The rounded share of finished parts over the days still processing; ``None`` when there is no such day or any of
    them has not been measured yet."""
    total = done = 0
    for day in days:
        if hearings.day_state(day) != "processing":
            continue
        progress = job_progress.job_progress(day, parts.get(day.id))
        if not progress.parts_total:
            return None
        total += progress.parts_total
        done += min(progress.parts_done, progress.parts_total)
    return round(100 * done / total) if total else None


def _duration(days: list[SpeechBatchJob]) -> float | None:
    known = [day.audio_duration_seconds for day in days if day.audio_duration_seconds is not None]
    return float(sum(known)) if known else None


def _passages(days: list[SpeechBatchJob], counts: dict[UUID, int | None]) -> int | None:
    """The passages to check over the complete days; ``None`` unless there is a complete day and every one has a known count."""
    complete = [day for day in days if day.status == JobStatus.SUCCEEDED]
    if not complete or any(counts.get(day.id) is None for day in complete):
        return None
    return sum(counts[day.id] or 0 for day in complete)


def _decision_of(
    dictation: DictationState, stored: decisions.DecisionSummary | None = None
) -> tuple[DecisionView, DecisionState]:
    """What the row says about the decision, and the state the status function is given.

    A hearing with a **stored decision** (``decisions.decision_summaries``, DIAAT-542, D29; only while ``decision_tab`` and
    ``hearing_records`` are on) says its stored state, its gap count as of the last decision write and ``source:
    "decision"``; the stored state wins over the dictation's ``Done`` tag, so a reopened decision is not Issued. Any other
    row: the state comes from the newest linked or own dictation, as Appendix A says, and the second value is ``none`` so
    the dictation and the Done tag decide (D28, Phase 1)."""
    if stored is not None and stored.state != "none":
        return (
            DecisionView(
                state=stored.state,
                missing=stored.missing,
                source="decision",
                has_issued_version=stored.has_issued_version,
            ),
            stored.state,
        )
    if dictation == "none":
        return DecisionView(), "none"
    return DecisionView(state="issued" if dictation == "done" else "draft", missing=None, source="dictation"), "none"


@dataclass
class _Context:
    """What a page's hydration read, by key."""

    stored: dict[UUID, Hearing]
    days: dict[UUID, list[SpeechBatchJob]]
    parts: dict[UUID, job_progress.PartCounts]
    workspaces: dict[UUID, tuple[int, int, bool]]
    dictations: dict[UUID, Transcription]
    linked: dict[UUID, list[UUID]]
    done: set[UUID]
    template_names: dict[UUID, str]
    passages: dict[UUID, int | None]
    stored_decisions: dict[UUID, decisions.DecisionSummary]


def _load(
    session: Session,
    user_id: UUID,
    jurisdiction_id: UUID,
    keys: list[tuple[UUID, str]],
    *,
    dictation_enabled: bool,
    recordings_enabled: bool,
    announcements: bool,
    repair_budget: int | None,
) -> _Context:
    stored_ids = [key for key, src in keys if src == _STORED]
    legacy_ids = [key for key, src in keys if src == _LEGACY]
    own_dictation_ids = [key for key, src in keys if src == _DICTATION]

    stored = (
        {h.id: h for h in session.exec(select(Hearing).where(col(Hearing.id).in_(stored_ids))).all()}
        if stored_ids
        else {}
    )

    days: dict[UUID, list[SpeechBatchJob]] = {}
    if recordings_enabled and (stored_ids or legacy_ids):  # off: no day is read, none is shown
        mine = (
            col(SpeechBatchJob.user_id) == user_id,
            col(SpeechBatchJob.jurisdiction_id) == jurisdiction_id,
        )
        wanted = or_(
            col(SpeechBatchJob.hearing_id).in_(stored_ids) if stored_ids else false(),
            and_(col(SpeechBatchJob.id).in_(legacy_ids), col(SpeechBatchJob.hearing_id).is_(None))
            if legacy_ids
            else false(),
        )
        jobs = session.exec(
            select(SpeechBatchJob).options(*without_transcripts(raiseload=True)).where(*mine, wanted)
        ).all()
        for job in jobs:
            days.setdefault(hearings.hearing_of(job), []).append(job)
        days = {key: hearings.order_days(group) for key, group in days.items()}

    all_days = [day for key, _ in keys for day in days.get(key, [])]  # in page order: the budget goes to the first rows
    parts = job_progress.part_counts(session, [day.id for day in all_days])
    passages = (
        review_counts.passages_to_check(
            session,
            all_days,
            announcements=announcements,
            **({} if repair_budget is None else {"budget": repair_budget}),
        )
        if all_days
        else {}
    )

    workspaces: dict[UUID, tuple[int, int, bool]] = {}
    if stored_ids:
        # The key and the three stored counts: never the bodies, which can be megabytes each.
        for row in session.execute(
            sa_select(
                HearingWorkspace.hearing_id,
                HearingWorkspace.notes_words,
                HearingWorkspace.notes_sections,
                HearingWorkspace.has_content,
            ).where(col(HearingWorkspace.hearing_id).in_(stored_ids))
        ).all():
            workspaces[_uuid(row.hearing_id)] = (row.notes_words, row.notes_sections, bool(row.has_content))

    dictations: dict[UUID, Transcription] = {}
    linked: dict[UUID, list[UUID]] = {}
    if dictation_enabled and (stored_ids or own_dictation_ids):
        wanted_dictations = []
        if own_dictation_ids:
            wanted_dictations.append(col(Transcription.id).in_(own_dictation_ids))
        if stored_ids:
            wanted_dictations.append(col(Transcription.hearing_id).in_(stored_ids))
        rows = session.exec(
            select(Transcription)
            .where(col(Transcription.user_id) == user_id, or_(*wanted_dictations))
            .order_by(col(Transcription.created_datetime).desc(), col(Transcription.id).desc())
        ).all()
        for row in rows:
            dictations[row.id] = row
            if row.hearing_id is not None:
                linked.setdefault(row.hearing_id, []).append(row.id)  # newest first (BD-G)
    done: set[UUID] = set()
    if dictations:
        done = {
            _uuid(transcription_id)
            for transcription_id in session.exec(
                select(col(TranscriptionTagAssociation.transcription_id))
                .join(Tag, col(Tag.id) == col(TranscriptionTagAssociation.tag_id))
                .where(
                    func.lower(col(Tag.name)) == DONE_TAG,
                    col(TranscriptionTagAssociation.transcription_id).in_(list(dictations)),
                )
            ).all()
        }

    template_ids = {h.template_id for h in stored.values() if h.template_id is not None}
    template_names: dict[UUID, str] = {}
    if template_ids:
        template_names = {
            _uuid(template_id): name
            for template_id, name in session.execute(
                sa_select(JurisdictionTemplate.id, JurisdictionTemplate.name).where(
                    col(JurisdictionTemplate.jurisdiction_id) == jurisdiction_id,
                    col(JurisdictionTemplate.id).in_(template_ids),
                )
            ).all()
        }
    # The stored decision of each stored hearing of the page: one query, none while a flag is off (BD-decision-9-1).
    stored_decisions = decisions.decision_summaries(session, list(stored))
    return _Context(
        stored, days, parts, workspaces, dictations, linked, done, template_names, passages, stored_decisions
    )


def _dictation_state(context: _Context, transcription_id: UUID | None) -> DictationState:
    if transcription_id is None:
        return "none"
    return "done" if transcription_id in context.done else "submitted"


def _hearing_item(key: UUID, src: str, context: _Context, *, visible: bool) -> SummaryItem | None:
    days = context.days.get(key, [])
    hearing = context.stored.get(key)
    if hearing is None and not days:
        return None  # deleted since the page was chosen
    if hearing is not None:
        record = hearings.HearingRecord(
            hearing.id,
            hearing.user_id,
            hearing.jurisdiction_id,
            hearing.metadata_ or {},
            hearing.created_datetime,
            hearing.updated_datetime,
            hearing_date=hearing.hearing_date,
            template_id=hearing.template_id,
            template_revision=hearing.template_revision,
            last_activity_at=hearing.last_activity_at,
        )
        created, updated = hearing.created_datetime, hearing.updated_datetime
        activity = hearing.last_activity_at or hearing.updated_datetime or hearing.created_datetime
    else:
        first = days[0]
        record = hearings.HearingRecord(
            first.id,
            first.user_id,
            first.jurisdiction_id,
            hearings.hearing_metadata(first.metadata_),
            first.created_datetime,
            first.updated_datetime,
            stored=False,
        )
        created, updated = first.created_datetime, first.updated_datetime
        activity = first.updated_datetime or first.created_datetime

    first_day_reference = (days[0].metadata_ or {}).get("case_reference") if days else None
    shown = hearings.hearing_case_reference(record.metadata.get("case_reference") or first_day_reference, days)
    if not isinstance(shown, str) or not visible:
        shown = None

    passages = _passages(days, context.passages)
    counts = inputs_of(days)
    linked = context.linked.get(key, [])
    dictation = _dictation_state(context, linked[0] if linked else None)
    notes = context.workspaces.get(key)
    decision, decision_state = _decision_of(dictation, context.stored_decisions.get(key))
    inputs = inputs_of(
        days,
        passages_to_check=passages,
        decision_state=decision_state,
        dictation=dictation,
        workspace_has_content=bool(notes and notes[2]),
    )
    status = status_of(inputs)
    # The hearing's own date if it has one, else the date of its first day.
    hearing_date = record.hearing_date or (hearings.day_date(days[0]) if days else None)
    return SummaryItem(
        id=key,
        kind="hearing",
        case_reference=shown,
        created_at=_iso(created),
        updated_at=_iso(updated),
        last_activity_at=_iso(activity),
        hearing_date=hearing_date.isoformat() if hearing_date else None,
        template=(
            TemplateView(record.template_id, context.template_names.get(record.template_id))
            if record.template_id is not None
            else None
        ),
        recording=RecordingView(
            state=recording_state(counts.days_total, counts.days_complete, counts.days_failed, counts.days_processing),
            days=counts.days_total,
            days_complete=counts.days_complete,
            days_failed=counts.days_failed,
            days_processing=counts.days_processing,
            failed_day_ids=[day.id for day in days if hearings.day_state(day) == "failed"],
            progress_percent=_progress_percent(days, context.parts),
            duration_seconds=_duration(days),
            passages_to_check=passages,
        ),
        notes=NotesView(words=notes[0], sections=notes[1]) if notes else None,
        decision=decision,
        dictation_ids=list(linked),
        status=status,
        status_label=STATUS_LABELS[status],
    )


def _dictation_item(key: UUID, context: _Context, *, visible: bool) -> SummaryItem | None:
    row = context.dictations.get(key)
    if row is None:
        return None  # deleted, or linked to a hearing, since the page was chosen
    name, reference = title_parts(row.title)
    dictation = _dictation_state(context, key)
    decision, decision_state = _decision_of(dictation)
    status = status_of(inputs_of([], decision_state=decision_state, dictation=dictation))
    return SummaryItem(
        id=key,
        kind="dictation",
        case_reference=reference if visible else None,
        created_at=_iso(row.created_datetime),
        updated_at=_iso(row.updated_datetime),
        last_activity_at=_iso(row.updated_datetime or row.created_datetime),
        hearing_date=None,
        template=TemplateView(None, name) if name else None,
        recording=RecordingView(),
        notes=None,
        decision=decision,
        dictation_ids=[],
        status=status,
        status_label=STATUS_LABELS[status],
    )


def hearing_summary(
    session: Session,
    user_id: UUID,
    jurisdiction_id: UUID,
    query: SummaryQuery,
    *,
    dictation_enabled: bool,
    recordings_enabled: bool,
    announcements: bool,
    repair_budget: int | None = None,
    now: datetime | None = None,
) -> SummaryPage:
    """One page of the caller's own hearings and dictations in one jurisdiction (DIAAT-389: nobody else's, whatever role
    they hold). ``repair_budget`` is how many cold passage counts may be worked out (a read of one transcript each) in this
    call; ``None`` is the default of ``review_counts``, 0 reads none. ``recordings_enabled`` is the jurisdiction's
    ``hearing_recordings`` switch: off, no recording day and no job from before hearings is a row or is read."""
    moment = now or datetime.now(UTC)
    keys, total = _page_keys(
        session,
        user_id,
        jurisdiction_id,
        query,
        dictation_enabled=dictation_enabled,
        recordings_enabled=recordings_enabled,
        now=moment,
    )
    if not keys:
        return SummaryPage([], total)
    context = _load(
        session,
        user_id,
        jurisdiction_id,
        keys,
        dictation_enabled=dictation_enabled,
        recordings_enabled=recordings_enabled,
        announcements=announcements,
        repair_budget=repair_budget,
    )
    visible = party_names_visible(jurisdiction_id)
    items = []
    for key, src in keys:
        item = (
            _dictation_item(key, context, visible=visible)
            if src == _DICTATION
            else _hearing_item(key, src, context, visible=visible)
        )
        if item is not None:
            items.append(item)
    return SummaryPage(items, total)


# --- the report (sign-off of the status mapping) -----------------------------------------------------------------


@dataclass(frozen=True)
class SummaryReport:
    """Counts per status of the items the summary returns. Counts only: no reference, name or id."""

    hearings: dict[str, int]
    dictations: dict[str, int]
    total: dict[str, int]
    blank: int = 0
    # Hearings with a complete day whose passage count is not in the cache (they cannot be Needs review until it is).
    passages_unknown: int = 0


def _owners(session: Session) -> list[tuple[UUID, UUID]]:
    pairs: set[tuple[UUID, UUID]] = set()
    for model in (Hearing, SpeechBatchJob, Transcription):
        for user_id, jurisdiction_id in session.execute(
            sa_select(model.user_id, model.jurisdiction_id)  # type: ignore[attr-defined]
            .where(col(model.user_id).is_not(None), col(model.jurisdiction_id).is_not(None))  # type: ignore[arg-type]
            .distinct()
        ).all():
            pairs.add((_uuid(user_id), _uuid(jurisdiction_id)))
    return sorted(pairs, key=str)


def _recordings_by_jurisdiction(session: Session) -> dict[UUID, bool]:
    """Each jurisdiction's ``hearing_recordings`` switch, as the route reads it from the caller's membership. A
    jurisdiction with no row is not in it (and counts as off: nobody can act in it)."""
    from transcribe_api.domain.jurisdictions import parse_settings

    return {
        row.id: parse_settings(row.settings, row.code).features.hearing_recordings
        for row in session.exec(select(Jurisdiction)).all()
    }


def summary_report(session: Session, *, dictation_enabled: bool = True, announcements: bool = False) -> SummaryReport:
    """Read-only: every caller's items through ``hearing_summary`` a page at a time, tallied by kind and status, each in
    the way its jurisdiction's ``hearing_recordings`` switch lets the route answer. It reads the passage counts from the
    cache only (``repair_budget=0``: nothing is worked out or written), so run
    ``python -m transcribe_api.domain.review_counts warm`` first for Needs review to be counted."""
    recordings = _recordings_by_jurisdiction(session)
    hearing_counts, dictation_counts = dict.fromkeys(STATUSES, 0), dict.fromkeys(STATUSES, 0)
    blank = unknown = 0
    for user_id, jurisdiction_id in _owners(session):
        offset = 0
        while True:
            page = hearing_summary(
                session,
                user_id,
                jurisdiction_id,
                SummaryQuery(limit=MAX_LIMIT, offset=offset),
                dictation_enabled=dictation_enabled,
                recordings_enabled=recordings.get(jurisdiction_id, False),
                announcements=announcements,
                repair_budget=0,
            )
            for item in page.items:
                blank += item.status not in STATUS_LABELS
                (hearing_counts if item.kind == "hearing" else dictation_counts)[item.status] += 1
                unknown += item.recording.days_complete > 0 and item.recording.passages_to_check is None
            session.rollback()  # no page holds a snapshot of the next
            offset += MAX_LIMIT
            if offset >= page.total:
                break
    return SummaryReport(
        hearings=hearing_counts,
        dictations=dictation_counts,
        total={key: hearing_counts[key] + dictation_counts[key] for key in STATUSES},
        blank=blank,
        passages_unknown=unknown,
    )


def format_report(report: SummaryReport) -> str:
    lines = ["Hearing summary counts per status (read-only; nothing was written).", ""]
    width = max(len(label) for label in STATUS_LABELS.values())
    lines.append(f"{'Status':<{width}}  {'Hearings':>9}  {'Dictations':>10}  {'Total':>7}")
    for key in STATUSES:
        lines.append(
            f"{STATUS_LABELS[key]:<{width}}  {report.hearings[key]:>9}  {report.dictations[key]:>10}  {report.total[key]:>7}"
        )
    lines += [
        (
            f"{'All':<{width}}  {sum(report.hearings.values()):>9}  {sum(report.dictations.values()):>10}  "
            f"{sum(report.total.values()):>7}"
        ),
        "",
        f"Items with a blank or unknown status: {report.blank}",
        f"Hearings with a complete day and no passage count in the cache: {report.passages_unknown}",
        "Passage counts are read from the cache only; run the review_counts warm command first so Needs review is counted.",
    ]
    return "\n".join(lines)


def run(argv: list[str], session: Session) -> str:
    from transcribe_api.domain import feature_flags

    parser = argparse.ArgumentParser(prog="python -m transcribe_api.domain.hearing_summary", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", help="count the summary's items per status, for sign-off (read-only)")
    report.add_argument("--json", action="store_true", help="as JSON")
    args = parser.parse_args(argv)
    result = summary_report(
        session,
        dictation_enabled=feature_flags.is_dictation_enabled(),
        announcements=feature_flags.is_transcript_announcements_enabled(),
    )
    return json.dumps(asdict(result), indent=2) if args.json else format_report(result)


def main(argv: list[str] | None = None) -> int:
    from transcribe_api.runtime.db_connection import get_engine

    with Session(get_engine()) as session:
        print(run(sys.argv[1:] if argv is None else argv, session))
    return 0


if __name__ == "__main__":
    sys.exit(main())

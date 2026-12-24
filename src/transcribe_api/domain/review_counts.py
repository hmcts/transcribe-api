"""The passages still to check of a recording, without loading its transcript (DIAAT-549b, D29).

``JobResponse.accuracy.low_confidence_count`` is computed on read from the whole transcript, and a list defers
the transcript (``interface_recording.without_transcripts``: it is megabytes for a long recording), so "Needs
review" could not be worked out from list data. This module answers it from a cache on the job row,
``transcription_job.review_counts``, repaired on read:

* a succeeded job whose cache still matches (same threshold, same announcements flag, and a ``basis`` equal to
  the job's ``updated_datetime``) answers from the cache, and nothing about the transcript is read;
* otherwise that one job's ``dialogue_entries`` are read (a ``select`` of the column for that job, never the
  page's), the passages are counted exactly as the Transcript page counts them (``to_dialogue_entries``, then
  ``compute_accuracy``), and only the ``review_counts`` column is written;
* at most ``MAX_REPAIRS`` jobs are repaired in one call, and none is started after ``MAX_REPAIR_SECONDS``. The
  others answer ``None``, "not known yet", and the next call repairs more. A job that is not ``succeeded`` answers ``None`` too.

Nothing at a write site knows about the cache: every correction (a correction, a word range, a merge, a rollback,
an accept, a speaker rename, a kind) goes through ``_save_entries``, which sets ``updated_datetime``, and so does
the poller's completion, so the basis changes with every edit and a stale count can never be served.

The count is passages, not words (``accuracy.low_confidence_count`` counts entries; section 2.3 of the spec).

``python -m transcribe_api.domain.review_counts warm [--dry-run] [--limit N]`` fills the cache for succeeded jobs
with a missing or stale count, one job at a time (bounded memory), so the first list a judge opens is not slow.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Text, cast, func
from sqlalchemy import update as sa_update
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Session, col, select

from transcribe_api.domain.models_recording import JobStatus, SpeechBatchJob
from transcribe_api.domain.transcript_entries import to_dialogue_entries
from transcribe_api.runtime.settings_recording import get_settings
from transcribe_api.stt.accuracy import DEFAULT_CONFIDENCE_THRESHOLD, compute_accuracy

# Jobs repaired in one call, and the seconds a call may spend starting repairs. Set from the spike in
# decisions/backend-6-review-counts.md (Postgres, synthetic transcripts): a cold repair takes about 0.1 s for a
# 1-hour recording (600 passages), 0.9 s for 8 hours and 2.3 s for 20 hours (12,000 passages), and a warm one 0.1
# ms of work (a page of 30 hours-long jobs: 3.4 s cold, 2 ms warm). Ten jobs of an hour each are about a second, but
# ten of 20 hours would be 23 s, so the count alone is not a bound: no repair is *started* once MAX_REPAIR_SECONDS
# have passed in the call (the first one always is, so a call always makes progress), which holds a request to about
# two seconds plus the one repair in flight. The jobs left over answer None ("checking") and the next call, or
# ``warm``, repairs them.
MAX_REPAIRS = 10
MAX_REPAIR_SECONDS = 2.0

WARM_BATCH_SIZE = 200


def _now() -> float:
    return time.monotonic()


def low_confidence_threshold() -> float:
    """The cutoff below which a passage is still to check: LOW_CONFIDENCE_THRESHOLD, or the code default.

    LOW_CONFIDENCE_THRESHOLD lets ops tune the review-highlighting cutoff per environment (e.g. via Key Vault)
    without a code change. An explicit None check, so an intentional 0.0 (flag nothing) is honoured rather than
    treated as unset. Settings validates the 0-1 range. The router's ``_review_threshold`` is this.
    """
    configured = get_settings().LOW_CONFIDENCE_THRESHOLD
    return configured if configured is not None else DEFAULT_CONFIDENCE_THRESHOLD


def basis_of(updated_datetime: datetime | None) -> str:
    """The cache's basis: the job's ``updated_datetime`` (every correction moves it), or empty for a job never updated."""
    return updated_datetime.isoformat() if updated_datetime is not None else ""


def is_current(cached: object, *, threshold: float, announcements: bool, basis: str) -> bool:
    """Whether a stored ``review_counts`` still answers for this threshold, flag and basis."""
    if not isinstance(cached, dict):
        return False
    count = cached.get("passages_to_check")
    return (
        isinstance(count, int)
        and not isinstance(count, bool)
        and cached.get("threshold") == threshold
        and cached.get("announcements") is announcements
        and cached.get("basis") == basis
    )


def _read_transcript(session: Session, job_id: UUID) -> tuple[list, datetime | None, JobStatus] | None:
    """One job's transcript column, its ``updated_datetime`` and its status, in one read, so the count and its basis
    describe the same state. A ``select`` of the columns, never the job object: nothing else is loaded and no
    object of the page's identity map is touched."""
    row = session.execute(
        select(SpeechBatchJob.dialogue_entries, SpeechBatchJob.updated_datetime, SpeechBatchJob.status).where(
            col(SpeechBatchJob.id) == job_id
        )
    ).first()
    if row is None:
        return None
    return list(row[0] or []), row[1], row[2]


def count_passages(job_id: UUID, status: JobStatus, entries: list, *, threshold: float, announcements: bool) -> int:
    """The passages still to check in these stored entries: what ``JobResponse.accuracy.low_confidence_count`` is.

    Reads the entries exactly as the page does (``to_dialogue_entries``: derived ids, announcements applied or
    hidden), then counts as ``compute_accuracy`` does. A succeeded job with no transcript has none to check."""
    job = SpeechBatchJob(id=job_id, status=status, dialogue_entries=entries)  # transient: never added to a session
    dialogue = to_dialogue_entries(job, announcements=announcements)
    if dialogue is None:
        return 0
    return compute_accuracy(dialogue, confidence_threshold=threshold).low_confidence_count


def _repair(session: Session, job_id: UUID, *, threshold: float, announcements: bool) -> tuple[int, dict] | None:
    """Read one job, count it and write the cache. Returns the count and what was stored, or ``None`` when the job
    is gone or is no longer succeeded."""
    snapshot = _read_transcript(session, job_id)
    if snapshot is None:
        return None
    entries, updated, status = snapshot
    if status != JobStatus.SUCCEEDED:
        return None
    count = count_passages(job_id, status, entries, threshold=threshold, announcements=announcements)
    stored = {
        "passages_to_check": count,
        "threshold": threshold,
        "announcements": announcements,
        "basis": basis_of(updated),
        "computed_at": datetime.now(UTC).isoformat(),
    }
    _write(session, job_id, updated, stored)
    return count, stored


def _write(session: Session, job_id: UUID, basis: datetime | None, stored: dict) -> None:
    """Write the ``review_counts`` column and nothing else (not ``updated_datetime``), in a transaction of its own so
    the caller's session keeps its objects loaded and its transaction untouched. Guarded by the basis: a job edited
    since it was read keeps whatever is newer, and the next call repairs it."""
    table = SpeechBatchJob.__table__
    changed_since = table.c.updated_datetime.is_(None) if basis is None else table.c.updated_datetime == basis
    with session.get_bind().engine.begin() as connection:
        connection.execute(sa_update(table).where(table.c.id == job_id, changed_since).values(review_counts=stored))


def passages_to_check(
    session: Session,
    jobs: Iterable[SpeechBatchJob],
    *,
    announcements: bool,
    budget: int = MAX_REPAIRS,
    seconds: float = MAX_REPAIR_SECONDS,
) -> dict[UUID, int | None]:
    """The passages still to check of each job, keyed by job id; ``None`` when not known (yet).

    ``jobs`` are the page's jobs as a list loads them (transcripts deferred). A job that is not ``succeeded`` is
    ``None``. A succeeded job answers from its cache when that matches; otherwise it is repaired (see the module
    docstring), up to ``budget`` jobs in this call and while fewer than ``seconds`` have passed since the call
    began (the first repair is always made). A job past either bound is ``None`` until a later call.
    """
    started = _now()
    threshold = low_confidence_threshold()
    result: dict[UUID, int | None] = {}
    repairs = 0
    for job in jobs:
        if job.status != JobStatus.SUCCEEDED:
            result[job.id] = None
            continue
        cached = job.review_counts
        if is_current(cached, threshold=threshold, announcements=announcements, basis=basis_of(job.updated_datetime)):
            result[job.id] = cached["passages_to_check"]  # type: ignore[index]
            continue
        if repairs >= budget or (repairs and _now() - started >= seconds):
            result[job.id] = None
            continue
        repairs += 1
        repaired = _repair(session, job.id, threshold=threshold, announcements=announcements)
        if repaired is None:
            result[job.id] = None
            continue
        count, stored = repaired
        set_committed_value(
            job, "review_counts", stored
        )  # the loaded object answers the same call again without a read
        result[job.id] = count
    return result


# ---------- the warm command ----------


@dataclass(frozen=True)
class WarmReport:
    dry_run: bool
    succeeded_jobs: int  # succeeded jobs looked at
    current: int  # already had a current count
    to_repair: int  # had none or a stale one, up to --limit (repaired unless dry_run)
    repaired: int
    transcript_bytes: int  # the JSON text of the transcripts it read, or would read on a dry run
    limit_reached: bool


def _stale_ids(rows: Sequence, *, threshold: float, announcements: bool) -> tuple[list[UUID], int]:
    stale = [
        row.id
        for row in rows
        if not is_current(
            row.review_counts,
            threshold=threshold,
            announcements=announcements,
            basis=basis_of(row.updated_datetime),
        )
    ]
    return stale, len(rows) - len(stale)


def _transcript_bytes(session: Session, job_id: UUID) -> int:
    size = session.execute(
        select(func.length(cast(SpeechBatchJob.dialogue_entries, Text))).where(col(SpeechBatchJob.id) == job_id)
    ).scalar_one_or_none()
    return int(size or 0)


def warm(
    session: Session,
    *,
    announcements: bool,
    dry_run: bool = False,
    limit: int | None = None,
    batch_size: int = WARM_BATCH_SIZE,
) -> WarmReport:
    """Fill the cache of succeeded jobs whose count is missing or stale, one job at a time (one transcript in memory
    at once). Looks at the small columns only to decide, in batches keyed by id. ``dry_run`` writes nothing: it
    counts the jobs and the transcript bytes it would read. ``limit``: repair no more than this many."""
    threshold = low_confidence_threshold()
    looked_at = current = to_repair = repaired = size = 0
    limit_reached = False
    last_id: UUID | None = None
    while True:
        query = (
            select(SpeechBatchJob.id, SpeechBatchJob.review_counts, SpeechBatchJob.updated_datetime)
            .where(col(SpeechBatchJob.status) == JobStatus.SUCCEEDED)
            .order_by(col(SpeechBatchJob.id))
            .limit(batch_size)
        )
        if last_id is not None:
            query = query.where(col(SpeechBatchJob.id) > last_id)
        rows = list(session.execute(query).all())
        if not rows:
            break
        last_id = rows[-1].id
        looked_at += len(rows)
        stale, fresh = _stale_ids(rows, threshold=threshold, announcements=announcements)
        current += fresh
        for job_id in stale:
            if limit is not None and to_repair >= limit:
                limit_reached = True
                break
            to_repair += 1
            size += _transcript_bytes(session, job_id)
            if not dry_run and _repair(session, job_id, threshold=threshold, announcements=announcements) is not None:
                repaired += 1
        session.rollback()  # ends the read transaction: no batch holds a snapshot of the next
        if limit_reached:
            break
    return WarmReport(
        dry_run=dry_run,
        succeeded_jobs=looked_at,
        current=current,
        to_repair=to_repair,
        repaired=repaired,
        transcript_bytes=size,
        limit_reached=limit_reached,
    )


def format_warm_report(report: WarmReport) -> str:
    return "\n".join(
        (
            "Dry run: nothing was written." if report.dry_run else "Review counts written.",
            f"Succeeded jobs looked at: {report.succeeded_jobs}",
            f"  with a current count: {report.current}",
            f"  with no count or a stale one: {report.to_repair}",
            f"Counts written: {report.repaired}",
            f"Transcript text {'it would read' if report.dry_run else 'read'}: {report.transcript_bytes} bytes",
            "Stopped at --limit." if report.limit_reached else "",
        )
    ).rstrip()


def run(argv: list[str], session: Session, *, announcements_default: bool | None = None) -> str:
    parser = argparse.ArgumentParser(prog="python -m transcribe_api.domain.review_counts", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    warm_parser = commands.add_parser(
        "warm",
        help="fill the passages-to-check cache of succeeded jobs with none or a stale one (writes only that column)",
    )
    warm_parser.add_argument(
        "--dry-run", action="store_true", help="count the jobs and the transcript bytes; write nothing"
    )
    warm_parser.add_argument("--json", action="store_true", help="as JSON")
    warm_parser.add_argument("--limit", type=int, help="repair no more than this many jobs")
    flag = warm_parser.add_mutually_exclusive_group()
    flag.add_argument(
        "--announcements",
        dest="announcements",
        action="store_true",
        default=None,
        help="count as if transcript_announcements is on",
    )
    flag.add_argument("--no-announcements", dest="announcements", action="store_false", help="count as if it is off")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    announcements = args.announcements
    if announcements is None:
        if announcements_default is not None:
            announcements = announcements_default
        else:
            from transcribe_api.domain import feature_flags

            announcements = feature_flags.is_transcript_announcements_enabled()
    report = warm(session, announcements=announcements, dry_run=args.dry_run, limit=args.limit)
    return json.dumps(asdict(report), indent=2) if args.json else format_warm_report(report)


def main(argv: list[str] | None = None) -> int:
    from transcribe_api.runtime.db_connection import get_engine

    with Session(get_engine()) as session:
        print(run(sys.argv[1:] if argv is None else argv, session))
    return 0


if __name__ == "__main__":
    sys.exit(main())

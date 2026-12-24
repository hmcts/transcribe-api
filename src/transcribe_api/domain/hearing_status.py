"""The one status of a hearing (DIAAT-549b, D3): seven words, one function, one table.

The list, the workspace header, Today and the command palette all show the status the API returns, so the
rule lives here and nowhere else (the web's own ``statusLabel`` override and its Done, To review, Pending,
Processing words are retired with it). ``docs/hearing-status.md`` is the documented mapping from every
existing status to these seven, for the product owner to confirm; a test fails when a recording job status
or a progress stage is missing from it.

``status_of`` is pure: it reads the counts and states in ``StatusInputs`` and nothing else, and it returns a
status for every combination, never a blank, an unknown or ``None``. ``hearing_summary`` (``GET
/api/hearing-summary``, DIAAT-549b) calls it for every row, and the label it returns comes from ``STATUS_LABELS``.
``python -m transcribe_api.domain.hearing_status report [--json]`` counts the items per status over the data model as
it is today, read-only, for the person who signs off the mapping.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Literal, get_args
from uuid import UUID

from sqlalchemy import func
from sqlmodel import Session, col, select

from transcribe_api.domain.hearings import DayState, day_state
from transcribe_api.domain.models_dictation import Tag, Transcription, TranscriptionTagAssociation
from transcribe_api.domain.models_recording import Hearing, JobStatus, SpeechBatchJob

Status = Literal["draft", "transcribing", "review", "drafting", "ready", "issued", "attention"]
DecisionState = Literal["none", "draft", "ready", "issued"]
DictationState = Literal["none", "submitted", "done"]

# The prototype's keys and words (P:1719 to 1722), in the order of a list or a count. The order the rule tries
# them in is in ``status_of``.
STATUS_LABELS: dict[Status, str] = {
    "draft": "Draft",
    "transcribing": "Transcribing",
    "review": "Needs review",
    "drafting": "Drafting decision",
    "ready": "Ready to issue",
    "issued": "Issued",
    "attention": "Needs attention",
}
STATUSES: tuple[Status, ...] = get_args(Status)

# The live dictation tag that means finished, compared case-insensitively (web DONE_MEETING_TAG).
DONE_TAG = "done"


@dataclass(frozen=True)
class StatusInputs:
    """What the status is made of. A day is one recording job (``hearings.day_state``): a job ``succeeded`` is
    complete, ``failed`` is failed, ``pending``, ``submitted`` and ``running`` are processing (every per-day
    stage of ``job_progress`` is processing). ``passages_to_check`` is ``None`` while it is not known (the
    transcript was not read), which is never "Needs review"."""

    days_total: int = 0
    days_complete: int = 0
    days_failed: int = 0
    days_processing: int = 0
    passages_to_check: int | None = None
    decision_state: DecisionState = "none"
    dictation: DictationState = "none"
    workspace_has_content: bool = False


def status_of(inputs: StatusInputs) -> Status:
    """The first of the seven that applies (D3). Total: the last rule is ``draft``."""
    # 1. Issued. A stored decision wins over the live Done tag: a reopened decision is not issued. An old failed
    #    day never hides an issued decision.
    if inputs.decision_state == "issued" or (inputs.decision_state == "none" and inputs.dictation == "done"):
        return "issued"
    # 2. Needs attention: a current failure, even while other days are complete or processing.
    if inputs.days_failed > 0:
        return "attention"
    # 3. Ready to issue is an explicit judge action, never inferred from completeness.
    if inputs.decision_state == "ready":
        return "ready"
    # 4. Drafting decision: a draft decision, or (with no stored decision) a submitted dictation or work in the
    #    workspace.
    if inputs.decision_state == "draft" or (
        inputs.decision_state == "none" and (inputs.dictation == "submitted" or inputs.workspace_has_content)
    ):
        return "drafting"
    # 5. Needs review: every day transcribed and some passage to check. An unknown count is not "some".
    if (
        inputs.days_total > 0
        and inputs.days_complete == inputs.days_total
        and inputs.passages_to_check is not None
        and inputs.passages_to_check > 0
    ):
        return "review"
    # 6. Transcribing: some day still processing.
    if inputs.days_processing > 0:
        return "transcribing"
    # 7. Draft: everything else.
    return "draft"


def inputs_of(
    days: Iterable[SpeechBatchJob | JobStatus | DayState],
    *,
    passages_to_check: int | None = None,
    decision_state: DecisionState = "none",
    dictation: DictationState = "none",
    workspace_has_content: bool = False,
) -> StatusInputs:
    """The inputs for a hearing from its days: jobs, job statuses or day states. The day counts come from
    ``hearings.day_state``, the one place a job status becomes complete, failed or processing."""
    states = [_day_state_of(day) for day in days]
    counts = Counter(states)
    return StatusInputs(
        days_total=len(states),
        days_complete=counts["complete"],
        days_failed=counts["failed"],
        days_processing=counts["processing"],
        passages_to_check=passages_to_check,
        decision_state=decision_state,
        dictation=dictation,
        workspace_has_content=workspace_has_content,
    )


def _day_state_of(day: SpeechBatchJob | JobStatus | DayState) -> DayState:
    if isinstance(day, SpeechBatchJob):
        return day_state(day)
    if isinstance(day, JobStatus):
        return day_state(SpeechBatchJob(audio_url="", status=day))
    return day


# The report.


@dataclass(frozen=True)
class StatusReport:
    """Counts per status. A count is of items a judge's list would hold: each hearing (a job from before hearings
    is a one-day hearing), and each dictation on its own (D20: no merge by case number; a linked
    dictation is counted by the summary report, not here). Counts only: no reference, name or id."""

    hearings: dict[str, int]
    dictations: dict[str, int]
    total: dict[str, int]
    blank: int = 0


def _zero() -> dict[str, int]:
    return dict.fromkeys(STATUSES, 0)


def _days_by_hearing(session: Session) -> dict[UUID, list[JobStatus]]:
    """The status of every day of every hearing: three columns, never a transcript."""
    days: dict[UUID, list[JobStatus]] = {}
    for job_id, hearing_id, status in session.exec(
        select(col(SpeechBatchJob.id), col(SpeechBatchJob.hearing_id), col(SpeechBatchJob.status))
    ).all():
        days.setdefault(hearing_id or job_id, []).append(JobStatus(status))
    return days


def _dictations(session: Session) -> list[bool]:
    """One entry per submitted dictation: whether it carries the Done tag."""
    done_ids = set(
        session.exec(
            select(col(TranscriptionTagAssociation.transcription_id))
            .join(Tag, col(Tag.id) == col(TranscriptionTagAssociation.tag_id))
            .where(func.lower(col(Tag.name)) == DONE_TAG)
        ).all()
    )
    return [transcription_id in done_ids for transcription_id in session.exec(select(col(Transcription.id))).all()]


def status_report(session: Session) -> StatusReport:
    """Read-only. Inputs that do not exist yet are what a record without them has: no stored decision, no
    workspace content, and a passage count that is not known (the review-count cache, ``review_counts``), so no
    hearing is counted as Needs review until the summary API supplies the count."""
    days = _days_by_hearing(session)
    for hearing_id in session.exec(select(col(Hearing.id))).all():
        days.setdefault(hearing_id, [])  # a hearing with no day yet (an empty durable one) is a Draft
    hearing_counts, dictation_counts = _zero(), _zero()
    blank = 0
    for statuses in days.values():
        key = status_of(inputs_of(statuses))
        blank += key not in STATUS_LABELS
        hearing_counts[key] += 1
    for is_done in _dictations(session):
        key = status_of(StatusInputs(dictation="done" if is_done else "submitted"))
        blank += key not in STATUS_LABELS
        dictation_counts[key] += 1
    return StatusReport(
        hearings=hearing_counts,
        dictations=dictation_counts,
        total={key: hearing_counts[key] + dictation_counts[key] for key in STATUSES},
        blank=blank,
    )


def format_report(report: StatusReport) -> str:
    lines = ["Hearing status counts (read-only; nothing was written).", ""]
    width = max(len(label) for label in STATUS_LABELS.values())
    lines.append(f"{'Status':<{width}}  {'Hearings':>9}  {'Dictations':>10}  {'Total':>7}")
    for key in STATUSES:
        lines.append(
            f"{STATUS_LABELS[key]:<{width}}  {report.hearings[key]:>9}  {report.dictations[key]:>10}  {report.total[key]:>7}"
        )
    lines += [
        "",
        f"Items with a blank or unknown status: {report.blank}",
        "Not yet in the data: stored decisions, workspace content and the passage counts. They count as none, no and",
        "unknown, so no hearing is Needs review, Drafting decision, Ready to issue or Issued yet, and a dictation",
        "is Drafting decision, or Issued when it carries the Done tag.",
    ]
    return "\n".join(lines)


def run(argv: list[str], session: Session) -> str:
    parser = argparse.ArgumentParser(prog="python -m transcribe_api.domain.hearing_status", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", help="count the items per status, for sign-off (read-only)")
    report.add_argument("--json", action="store_true", help="as JSON")
    args = parser.parse_args(argv)
    result = status_report(session)
    return json.dumps(asdict(result), indent=2) if args.json else format_report(result)


def main(argv: list[str] | None = None) -> int:
    from transcribe_api.runtime.db_connection import get_engine

    with Session(get_engine()) as session:
        print(run(sys.argv[1:] if argv is None else argv, session))
    return 0


if __name__ == "__main__":
    sys.exit(main())

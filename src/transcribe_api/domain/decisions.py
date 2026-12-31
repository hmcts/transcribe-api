"""A hearing's stored decision, the one rule for its status, and the judge's paragraph edits (DIAAT-547, DIAAT-562,
DIAAT-539, DIAAT-542, DIAAT-543, D28, D33, D38, D40; spec ``decision-ask.md`` units ``decision-5-api-store-status``,
``decision-5b-api-status``, ``decision-6-api-edit-save`` and ``decision-7-api-versions``).

A decision is **not** stored when it is read: ``read_decision`` builds the document from the hearing's own data
(``domain/decision_inputs``) with the judge's stored edits and quotes applied, and writes nothing. A row is made by an
explicit ``start_decision`` (``PUT``), which writes version 1, makes the hearing durable (so that deleting its last
recording day can never take the judge's decision with it, D4) and, like every write here, counts as activity.

**Stored status and effective state.** The row keeps the *stored* status: ``draft``, ``ready`` or ``issued``. What the
judge sees is the *effective* state (DA-13): ``ready`` only while the stored status is ``ready`` **and** the document's
``content_hash`` still equals the ``ready_hash`` taken when it was marked, otherwise ``draft``: changing an answer,
editing text, adding or removing a quote takes a ready decision back to Drafting without anyone writing the row. The hash
is a SHA-256 of the canonical JSON of every block's paragraph texts, the quotes' ids and the template revision.

**One rule for the status** (``set_status``): every route to ready or issued applies it on the server. ``ready`` needs no
gaps; ``issued`` needs the effective state ``ready`` and the pinned template file to be retrievable (an issued decision
must stay downloadable, D32). ``draft`` from ``ready`` clears the ready mark; ``draft`` from ``issued`` is the reopen
(DA-13, provisional, D28): a new version that is a draft copy of the issued one, the issued version stays locked. An issue
and a reopen each add a version; ready and back to draft are written into the working version (see ``KEPT_KINDS``), and
ready, issue and reopen each write one audit row (ids, states and counts only). The write is a compare-and-set on ``version``: a stale one is 409 ``decision_changed`` with the
current document.

**The issued version is locked.** An issued decision is read from its locked snapshot only and never from the hearing's
live data; no code path updates a locked version row (``models_recording`` refuses it on the ORM as well, and a test
searches this module for writes to the table).

Nothing here logs or audits what the judge wrote.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import exists as sa_exists
from sqlalchemy import select as sa_select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from transcribe_api import jurisdiction_templates, setting_history
from transcribe_api.documents import decision_preview
from transcribe_api.documents.content_lists import ContentList, by_id
from transcribe_api.documents.decision_docx import case_reference_of, texts_of
from transcribe_api.documents.decision_model import (
    MAX_NOTES_CHARS,
    DecisionDocument,
    DecisionInputs,
    DecisionState,
    DocumentView,
    Gap,
    Paragraph,
    Quote,
)
from transcribe_api.documents.template_layout import LayoutTooLarge, layout_of
from transcribe_api.documents.uploaded_templates import (
    TemplateField,
    TemplateFileError,
    check_values_detailed,
    dictation_sections,
    modernise,
)
from transcribe_api.domain import (
    decision_changes,
    decision_inputs,
    feature_flags,
    hearings,
    review_counts,
    transcript_entries,
)
from transcribe_api.domain.audit import (
    DECISION_ISSUED,
    DECISION_READY,
    DECISION_REOPENED,
    DECISION_RESTORED,
    SUCCESS,
    record_audit,
)
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
from transcribe_api.domain.job_history import ANOTHER_USER
from transcribe_api.domain.jurisdictions import ActiveJurisdiction
from transcribe_api.domain.models_dictation import judge_display_name
from transcribe_api.domain.models_recording import (
    DialogueEntry,
    Hearing,
    HearingDecision,
    HearingDecisionVersion,
    HearingWorkspace,
    SpeechBatchJob,
)
from transcribe_api.stt.announcements import ANNOUNCEMENT

logger = logging.getLogger(__name__)

DRAFT = "draft"
READY = "ready"
ISSUED = "issued"
STATUSES = (DRAFT, READY, ISSUED)

# What made a version (``HearingDecisionVersion.kind``).
KIND_STARTED = "started"
KIND_READY = "ready"
KIND_ISSUED = "issued"
KIND_REOPENED = "reopened"
KIND_DRAFT = "draft"
KIND_EDIT = "edit"
KIND_RESET = "reset"
KIND_RESTORED = "restored"
KIND_QUOTE = "quote"
# Made by the judge ("Create version"): the working version kept as it is from then on.
KIND_SAVED = "saved"

# Versions (agreed 2026-12-31): the judge makes one with "Create version"; saving does not. The newest version is the
# working version while it is not kept: every save (an edit, a reset, a quote, a template move, ready or back to draft)
# is written into it. A version is kept, and the next save starts a new working version, when the judge creates one
# (``saved``), when the decision is started (``started``), and when it is issued (``locked``). A restore and a reopen of
# an issued decision add a version of their own, so what was there before stays in the list.
KEPT_KINDS = frozenset({KIND_STARTED, KIND_SAVED})

# The plain-words lines of a version (``summary``). None holds a judge's text. The wording is provisional (D28, D24).
LINE_READY = "Marked as ready"
LINE_ISSUED = "Marked as issued. This version is locked."
LINE_REOPENED = "Made a new version of the issued decision"
LINE_DRAFT = "Back to draft"
LINE_TEMPLATE_CHANGED = "Changed template"
LINE_RESET_TO_SOURCE = "Reset “{label}” to the filled-in text"

# Saving a box's edit (decision-6, DA-10, DA-12): the limits, and how long saves by one person are one version.
MAX_PARAGRAPHS = 500
MAX_PARAGRAPH_CHARS = 50_000
MAX_EDIT_CHARS = 200_000

# The version list and a restore (decision-7, DA-12). The wording is provisional (D24: the content area confirms it).
VERSIONS_PAGE_SIZE = 50
MAX_VERSION_NUMBER = 2_147_483_647  # the column is a 32-bit integer: a larger number is no version
LINE_RESTORED = "Restored version {number}"
LINE_NOT_IN_TEMPLATE = "Not restored: “{label}” is not in this template"
LINE_NOT_EDITABLE = "Not restored: “{label}” cannot be edited in this template"
LINE_NOT_AN_ANSWER = "Not restored: the answer to “{label}” is no longer one it takes"
LINE_QUOTES_REMOVED = "Removed all quotes"
LINE_QUOTED = "Quoted {speaker} at {time} under “{label}”"
LINE_QUOTE_REMOVED = "Removed the quote at {time}"
UNKNOWN_SPEAKER = "Unknown speaker"

# The refusals' codes and wording (the area's ``{code, message}`` shape).
NO_TEMPLATE = "no_template"
TEMPLATE_NOT_AVAILABLE = "template_not_available"
TEMPLATE_FILE_MISSING = "template_file_missing"
TEMPLATE_TOO_LARGE_TO_SHOW = "template_too_large_to_show"
NOTES_TOO_LONG = "notes_too_long"
NO_DECISION = "no_decision"
VERSION_NOT_FOUND = "version_not_found"
DECISION_CHANGED = "decision_changed"
DECISION_NOT_READY = "decision_not_ready"
DECISION_ISSUED_CODE = "decision_issued"
NOT_EDITABLE = "not_editable"
TOO_LONG = "too_long"
INVALID_TEXT = "invalid_text"
NO_QUOTE_TARGET = "no_quote_target"
SEGMENT_NOT_FOUND = "segment_not_found"
NOT_SPEECH = "not_speech"
JOB_NOT_FOUND = "job_not_found"
QUOTE_NOT_FOUND = "quote_not_found"


class Refused(Exception):
    """A request the decision cannot take: ``status`` and ``code`` as the API answers them. ``problems`` (controlled
    values, never a judge's text), ``gaps`` (a ``decision_not_ready``) and ``document`` (a ``decision_changed``) are
    carried for the answer."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        problems: list[str] | None = None,
        gaps: list[Gap] | None = None,
        document: DecisionDocument | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.problems = problems
        self.gaps = gaps
        self.document = document
        super().__init__(message)


# --- small things ------------------------------------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(moment: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes; the value is UTC either way.
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _iso(moment: datetime | None) -> str | None:
    moment = _aware(moment)
    return moment.isoformat() if moment else None


def lists_for(jurisdiction: ActiveJurisdiction, fields: list[Any]) -> dict[str, ContentList]:
    """The jurisdiction's content lists, read only when the template has a question or box that reads one (as
    ``template_texts`` does)."""
    if not any(f.content_list for f in modernise(fields)):
        return {}
    return by_id(jurisdiction_templates.jurisdiction_lists(jurisdiction.id))


def content_hash(document: DecisionDocument) -> str:
    """SHA-256 of the canonical JSON of every block's paragraph texts (a gap's marker included), the quotes' ids and the
    template revision (DA-13): what the judge would read in the decision, so a change to any of them is a change."""
    payload = {
        "blocks": {tag: [p.text for p in block.paragraphs] for tag, block in sorted(document.blocks.items())},
        "quotes": [quote.id for quote in document.quotes],
        "template": document.template.revision,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def effective_state(stored_status: str, ready_hash: str | None, current_hash: str) -> DecisionState:
    """What the judge sees (DA-13): ``issued`` stays; ``ready`` only while the content is what was marked ready."""
    if stored_status == ISSUED:
        return ISSUED
    if stored_status == READY and ready_hash is not None and ready_hash == current_hash:
        return READY
    return DRAFT


def _word_counts(document: DecisionDocument) -> dict[str, int]:
    return {
        tag: len(" ".join(p.text for p in block.paragraphs).split())
        for tag, block in document.blocks.items()
        if block.paragraphs
    }


# --- reading ------------------------------------------------------------------------------------------------------------


def decision_row(session: Session, hearing_id: UUID, *, lock: bool = False) -> HearingDecision | None:
    query = select(HearingDecision).where(col(HearingDecision.hearing_id) == hearing_id)
    if lock:
        query = query.with_for_update()
    return session.exec(query).first()


@dataclass(frozen=True)
class DecisionSummary:
    """What the hearing list shows of a stored decision (DIAAT-542, D29): the **stored** status (``none`` when the hearing
    has no stored decision), the gaps counted at the last write (``None`` without a row) and when that was. Never the
    effective state and never a document."""

    state: DecisionState = "none"
    missing: int | None = None
    updated_at: datetime | None = None
    # A version was issued (DIAAT-542): still true after a reopen, so the list's delete warns that it goes too.
    has_issued_version: bool = False


NO_WORKSPACE = -1
"""``hearing_decision.ready_workspace_revision`` when the hearing had no workspace at the ready mark: a revision is never
negative, so any workspace saved since differs from it."""


def _listed_state(
    status: str,
    decided: datetime | None,
    worked: datetime | None,
    checked_revision: int | None,
    workspace_revision: int | None,
) -> str:
    """The state the list shows for a stored status: an unknown one is ``draft``, and a ``ready`` whose hearing's workspace
    has been saved since the ready mark is ``draft`` (DIAAT-542 AC 4.3.3, see ``decision_summaries``). Since the mark is
    the workspace revision it checked (``checked_revision``), a workspace with another revision has been saved since: a
    revision is given in the save's own write, so a save that overlapped the mark is never missed, as a time given before
    the commit can be. A workspace cleared since (``workspace_revision`` is ``None``: no row) has moved on too, unless the
    mark found none either. A mark from before 0036 (no revision) falls back to the times: saved after the decision's last
    write; a workspace cleared since is not seen then."""
    if status not in STATUSES:
        return DRAFT
    if status != READY:
        return status
    if checked_revision is not None:
        now = NO_WORKSPACE if workspace_revision is None else workspace_revision
        return DRAFT if now != checked_revision else READY
    if workspace_revision is None:
        return status
    if worked is not None and (decided is None or worked > decided):
        return DRAFT
    return status


def _workspace_revision(session: Session, hearing_id: UUID) -> int:
    """The revision of the hearing's workspace (``NO_WORKSPACE``: it has none), as a ready mark records it."""
    revision = session.exec(
        select(col(HearingWorkspace.revision)).where(col(HearingWorkspace.hearing_id) == hearing_id)
    ).first()
    return NO_WORKSPACE if revision is None else revision


def decision_summaries(session: Session, hearing_ids: Iterable[UUID]) -> dict[UUID, DecisionSummary]:
    """The decision state of each hearing, for the hearing-summary list (``domain/hearing_summary.py``): one entry for every
    id given, made in **one query** however many ids there are (none for no ids).

    **The state is the stored one** (``draft``, ``ready`` or ``issued``; ``none`` for a hearing with no stored decision; a
    stored value this code does not know reads ``draft``, never a blank), and ``missing`` is ``hearing_decision.gap_count``:
    the gaps as of the last decision write, ``None`` when there is no row or that write did not count them. The list does
    not work out the effective state (DA-13), because that builds a document for every row. Instead (DIAAT-542 AC 4.3.3)
    a stored ``ready`` reads ``draft`` when the hearing's workspace (its answers, dictation and notes) has been saved since
    the ready mark (its revision is not the one the mark checked, ``_listed_state``): the commonest way a ready decision
    stops being ready. It is a few more columns in the same query.
    A legal text list or the template changing after ready is not seen here; opening the decision reads it as ``draft``
    (DA-13) and the list is right again from the next write. A workspace cleared after ready reads ``draft`` too (its
    revision is gone), except for a mark from before 0036, which has no revision to compare. A workspace save that changed nothing reads ``draft``, which errs on the safe side (D29 measures the list's
    performance).

    **Off means none.** Unless ``decision_tab`` and ``hearing_records`` (as the retention guard of D38 lets it be) are both
    on, every id is ``none`` and the database is not asked, so the list behaves as it did before the decision store: the
    dictation's ``Done`` tag stays the word for a hearing with no stored decision (D28, Phase 1).

    Only the four columns the list needs are read, never ``edits`` or ``quotes``. The ids are the caller's own hearings
    (the summary chose them); the function does not check the owner and is not for a route that takes ids from a request."""
    ids = list(dict.fromkeys(hearing_ids))
    found: dict[UUID, DecisionSummary] = {}
    if ids and feature_flags.is_decision_tab_enabled() and feature_flags.is_hearing_records_enabled():
        rows = session.execute(
            sa_select(
                HearingDecision.hearing_id,
                HearingDecision.status,
                HearingDecision.gap_count,
                HearingDecision.updated_datetime,
                HearingDecision.ready_workspace_revision,
                HearingDecision.revision,
                HearingDecision.ready_workspace_mark,
                HearingWorkspace.updated_datetime,
                HearingWorkspace.revision,
                sa_exists()
                .where(
                    col(HearingDecisionVersion.decision_id) == col(HearingDecision.id),
                    col(HearingDecisionVersion.locked).is_(True),
                )
                .correlate(HearingDecision),
            )
            .outerjoin(HearingWorkspace, col(HearingWorkspace.hearing_id) == col(HearingDecision.hearing_id))
            .where(col(HearingDecision.hearing_id).in_(ids))
        ).all()
        found = {
            hearing_id: DecisionSummary(
                state=_listed_state(
                    status,
                    _aware(updated),
                    _aware(worked),
                    # The workspace revision is trusted only while the decision is at the write that recorded it (0037):
                    # any later write, a mark by a pod that does not record it among them, moves the revision on, and
                    # the mark is read by the times.
                    checked if mark is not None and mark == decision_revision else None,
                    workspace_revision,
                ),
                missing=gap_count,
                updated_at=_aware(updated),
                has_issued_version=bool(issued_version),
            )
            for (
                hearing_id,
                status,
                gap_count,
                updated,
                checked,
                decision_revision,
                mark,
                worked,
                workspace_revision,
                issued_version,
            ) in rows
        }
    return {hearing_id: found.get(hearing_id, DecisionSummary()) for hearing_id in ids}


def _version_row(session: Session, decision_id: UUID, number: int) -> HearingDecisionVersion | None:
    return session.exec(
        select(HearingDecisionVersion).where(
            col(HearingDecisionVersion.decision_id) == decision_id, col(HearingDecisionVersion.number) == number
        )
    ).first()


@dataclass(frozen=True)
class Built:
    """A decision document built from the hearing's data, with what a write needs of it."""

    document: DecisionDocument
    template: jurisdiction_templates.TemplateVersion
    data: decision_inputs.HearingWorkingData
    inputs: DecisionInputs
    hash: str
    fields: list[Any] = field(default_factory=list)
    derived: dict[str, list[Paragraph]] = field(default_factory=dict)
    extras: dict[str, list[Paragraph]] = field(default_factory=dict)
    quoted: dict[str, list[str]] = field(default_factory=dict)
    lists: dict[str, ContentList] = field(default_factory=dict)


def _template_of(
    session: Session, jurisdiction: ActiveJurisdiction, user: AuthenticatedUser, template_id: UUID, revision: str | None
) -> jurisdiction_templates.TemplateVersion:
    """The template version the decision is pinned to, with its file. 404 ``template_not_available`` when it cannot be
    used any more (a deleted one with no usable history, a version this judge may not use)."""
    template = jurisdiction_templates.template_version(session, jurisdiction.id, template_id, user.id, revision)
    if template is None or template.content is None:
        raise Refused(404, TEMPLATE_NOT_AVAILABLE, "This template is not available in this jurisdiction.")
    return template


def derived_hash(texts: list[str]) -> str:
    """SHA-256 of the canonical JSON of the paragraph texts a box's sources give (no edit, no gap marker): the
    ``base_hash`` an edit is made from, so that a later read can tell the source has changed since (DA-11)."""
    canonical = json.dumps(list(texts), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _edits_of(raw: dict[str, Any] | None) -> dict[str, list[Paragraph]]:
    """The paragraph lists of the stored edits (``{tag: {paragraphs, edited_at, base_hash}}``)."""
    edits: dict[str, list[Paragraph]] = {}
    for tag, edit in (raw or {}).items():
        paragraphs = edit.get("paragraphs") if isinstance(edit, dict) else None
        if isinstance(paragraphs, list):
            edits[tag] = [Paragraph.model_validate(p) for p in paragraphs]
    return edits


def _quotes_of(row: HearingDecision | None) -> list[Quote]:
    return [Quote.model_validate(q) for q in ((row.quotes if row else None) or [])]


def _inline_of(raw: dict[str, Any] | None) -> dict[str, frozenset[str]]:
    """The quotes whose paragraphs are inside a box's stored edit (``quotes_inline``, DA-15): they print as the judge left
    them, so they are not printed again under the box."""
    found: dict[str, frozenset[str]] = {}
    for tag, edit in (raw or {}).items():
        ids = edit.get("quotes_inline") if isinstance(edit, dict) else None
        if isinstance(ids, list) and ids:
            found[tag] = frozenset(i for i in ids if isinstance(i, str))
    return found


def _with_presence(session: Session, hearing_id: UUID, document: DecisionDocument) -> DecisionDocument:
    """Each quote's ``segment_present``: whether its passage is still in its recording (a merge gives the result a new id,
    and the quote keeps its words and its time), read the way the Transcript page reads the passages. Nothing is read when
    there are no quotes."""
    if not document.quotes:
        return document
    announcements = feature_flags.is_transcript_announcements_enabled()
    present: dict[str, set[str]] = {}
    for day in hearings.days_of(session, hearing_id):
        present[str(day.id)] = {
            entry.id
            for entry in transcript_entries.to_dialogue_entries(day, announcements=announcements) or []
            if entry.id
        }
    quotes = [
        q.model_copy(update={"segment_present": q.segment_id in present.get(q.recording_id, set())})
        for q in document.quotes
    ]
    return document.model_copy(update={"quotes": quotes})


def _build(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision | None,
    *,
    pin: tuple[UUID, str | None] | None = None,
    with_layout: bool = True,
    edits: dict[str, Any] | None = None,
    quotes: list[Any] | None = None,
) -> Built:
    """The document of the hearing's data under the decision's pinned template (the stored pin, else ``pin``, else the
    hearing's), with the stored edits and quotes (``edits`` and ``quotes``, in the stored form, stand in for the row's: a
    save builds the document its edit would make, a restore the document of what it puts back). A box whose source has changed since it was edited says so (``source_changed``,
    DA-11). The state is ``none`` (a live-derived document) or ``draft``: the caller sets the effective state."""
    if pin is not None:
        template_id, revision = pin
    elif row is not None:
        template_id, revision = row.template_id, row.template_revision
    elif record.template_id is not None:
        template_id, revision = record.template_id, record.template_revision
    else:
        raise Refused(409, NO_TEMPLATE, "Choose a template for this hearing first.")
    template = _template_of(session, jurisdiction, user, template_id, revision)
    data = decision_inputs.working_data_of(record, hearings.get_workspace(session, record.id))
    if data.notes is not None and len(data.notes) > MAX_NOTES_CHARS:
        # A workspace keeps longer notes than a decision takes: said, and nothing of them is cut.
        raise Refused(
            422, NOTES_TOO_LONG, "Your notes are too long to go in the decision. Shorten them, then open it again."
        )
    fields = modernise(template.fields)
    inputs = data.inputs_for(template_id, template.revision, fields)
    lists = lists_for(jurisdiction, template.fields)
    number = jurisdiction_templates.template_version_number(session, jurisdiction.id, template.id, template.revision)
    stored_edits = edits if edits is not None else ((row.edits if row else None) or {})
    try:
        made = decision_preview.build(
            template,
            inputs,
            lists,
            jurisdiction.current.shown_name,
            judge_display_name(user),
            edits=_edits_of(stored_edits),
            quotes=_quotes_of(row) if quotes is None else [Quote.model_validate(q) for q in quotes],
            inline=_inline_of(stored_edits),
            state="draft" if row is not None else "none",
            version=row.revision if row is not None else None,
            saved_at=_iso(row.updated_datetime or row.created_datetime) if row is not None else None,
            version_number=number,
            with_layout=with_layout,
        )
    except decision_preview.InputsRefused as refused:
        raise Refused(400, refused.code, refused.message, problems=refused.problems) from None
    except LayoutTooLarge:
        raise Refused(
            422, TEMPLATE_TOO_LARGE_TO_SHOW, "This template is too large to show here. It can still be downloaded."
        ) from None
    except TemplateFileError:
        raise Refused(409, TEMPLATE_FILE_MISSING, "The template file could not be read.") from None
    document = _flag_changed_sources(made, stored_edits)
    document = _with_presence(session, record.id, document)
    return Built(
        document, template, data, inputs, content_hash(document), fields, made.derived, made.extras, made.quoted, lists
    )


def _flag_changed_sources(made: decision_preview.Built, stored_edits: dict[str, Any]) -> DecisionDocument:
    """``source_changed`` on every edited box whose sources now give other words than they did when it was edited."""
    document = made.document
    changed = {
        tag
        for tag, edit in stored_edits.items()
        if tag in document.blocks
        and document.blocks[tag].edited
        and isinstance(edit, dict)
        and edit.get("base_hash")
        and edit["base_hash"] != derived_hash([p.text for p in made.derived.get(tag, [])])
    }
    if not changed:
        return document
    blocks = {
        tag: block.model_copy(update={"source_changed": True}) if tag in changed else block
        for tag, block in document.blocks.items()
    }
    return document.model_copy(update={"blocks": blocks})


def _with_state(session: Session, built: Built, row: HearingDecision) -> DecisionDocument:
    """The built document with the row's effective state, version and times, and whether an earlier version was issued
    (a reopened decision is a draft that keeps its issued version: deleting the hearing deletes it too, DIAAT-542)."""
    return built.document.model_copy(
        update={
            "state": effective_state(row.status, row.ready_hash, built.hash),
            "version": row.revision,
            "saved_at": _iso(row.updated_datetime or row.created_datetime),
            "issued_at": _iso(row.issued_at),
            "has_issued_version": _has_issued_version(session, row),
        }
    )


def _has_issued_version(session: Session, row: HearingDecision) -> bool:
    """Whether the decision has a locked (issued) version. Version 1 is never one, so a new decision asks nothing."""
    if row.status == ISSUED:
        return True
    if row.version < 2:
        return False
    return (
        session.exec(
            select(col(HearingDecisionVersion.id))
            .where(col(HearingDecisionVersion.decision_id) == row.id, col(HearingDecisionVersion.locked).is_(True))
            .limit(1)
        ).first()
        is not None
    )


def _snapshot(built: Built, edits: dict[str, Any], quotes: list[Any]) -> dict[str, Any]:
    """What a version keeps (the table's ``snapshot``): the materialised block texts as a document without its layout (the
    layout is the template file's, found by its hash), the edits, the quotes, the template pin with its file's hash, the
    answers and the word count of each box, and what ``decision_changes.summary_lines`` compares to say what changed in
    plain words: ``choices`` (the answer to each answered choice question, as text: the template's own options, and an
    answer of the judge's own only as "their own answer") and
    ``dictation`` (the words and a hash of what was dictated for each dictated box, so a change is seen whatever an edit
    prints). A working version's is written again at each save into it; a kept one's never."""
    return {
        "document": built.document.model_copy(update={"layout": []}).model_dump(mode="json"),
        "edits": copy.deepcopy(edits),
        "quotes": copy.deepcopy(quotes),
        "template": {
            "id": str(built.template.id),
            "revision": built.template.revision,
            "sha256": built.template.sha256,
        },
        "answers": copy.deepcopy(built.inputs.values),
        "word_counts": _word_counts(built.document),
        "choices": _choices_of(built),
        "dictation": _dictation_of(built),
    }


_CHOICE_TYPES = ("dropdown", "multi_select", "yes_no")
# What a summary says for an answer the judge typed under "Other": that there is one, never its words.
OWN_ANSWER = "an answer of your own"


def _choice_names(f: TemplateField, lists: dict[str, ContentList]) -> dict[str, str]:
    """What a judge can choose for a choice question, by the value stored, as a summary names it: the options typed in
    the template, or the titles of its content list's items (retired ones too: an answer may have one)."""
    if not f.content_list:
        return {option: option for option in f.options}
    chosen_from = lists.get(f.content_list)
    return {item.id: item.title for item in chosen_from.items} if chosen_from else {}


def _choices_of(built: Built) -> dict[str, str]:
    """The answer to each answered choice question as the line of the Versions list may show it (``decision_changes``):
    the names of the choices offered, and ``OWN_ANSWER`` for anything else (the judge's own words, under "Other")."""
    choices: dict[str, str] = {}
    for f in built.fields:
        block = built.document.blocks.get(f.tag)
        if f.type not in _CHOICE_TYPES or block is None or block.kind != "question" or block.state != "filled":
            continue
        value = built.inputs.values.get(f.tag)
        if isinstance(value, bool):
            choices[f.tag] = "Yes" if value else "No"
            continue
        given = [value] if isinstance(value, str) else value if isinstance(value, list) else []
        names = _choice_names(f, built.lists)
        shown = [names.get(item, names.get(item.strip(), OWN_ANSWER)) for item in given if item.strip()]
        if shown:
            choices[f.tag] = ", ".join(shown)
    return choices


def _dictation_of(built: Built) -> dict[str, dict[str, Any]]:
    """What was dictated for each dictated box: its number of words and a hash of the text (never the text)."""
    sections = built.inputs.sections or {}
    out: dict[str, dict[str, Any]] = {}
    for f in dictation_sections(built.fields):
        text = "\n\n".join(sections.get(f.tag, []))
        out[f.tag] = {"words": len(text.split()), "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    return out


def _snapshot_document(session: Session, snapshot: dict[str, Any], *, with_layout: bool = True) -> DecisionDocument:
    """The document a version's snapshot holds, with its layout made again from the template file the version was pinned to
    (found by its hash). If that file cannot be shown the document still reads (its blocks are in the snapshot), with an
    empty layout. Nothing of the hearing's live data is read."""
    document = DecisionDocument.model_validate(snapshot["document"])
    layout = []
    if with_layout:
        content = setting_history.file_of(session, snapshot["template"]["sha256"])
        if content is not None:
            try:
                layout = decision_preview.apply_layout(layout_of(content), texts_of(document), [])
            except (TemplateFileError, LayoutTooLarge):
                layout = []
    return document.model_copy(update={"layout": layout})


def _issued_document(session: Session, row: HearingDecision, *, with_layout: bool = True) -> DecisionDocument:
    """An issued decision, read from its locked snapshot only: the hearing's live answers, dictation and notes, and the
    template as it is now, are not consulted. The layout is the pinned template file's, found by its hash; if that file
    cannot be shown the document still reads (its blocks are in the snapshot), with an empty layout."""
    locked = _version_row(session, row.id, row.version)
    if locked is None or not locked.locked:  # pragma: no cover - an issued row always has its locked version
        raise Refused(409, DECISION_CHANGED, "This decision changed. Reload it.")
    document = _with_presence(
        session, row.hearing_id, _snapshot_document(session, locked.snapshot, with_layout=with_layout)
    )
    return document.model_copy(
        update={
            "state": ISSUED,
            "version": row.revision,
            "saved_at": _iso(locked.created_datetime),
            "issued_at": _iso(row.issued_at),
            "has_issued_version": True,
        }
    )


def read_decision(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    *,
    with_layout: bool = True,
) -> DecisionDocument:
    """The decision as the page draws it, and nothing written (DA-7).

    No stored row: the live-derived document of the hearing's pinned template (``state`` ``none``, ``version`` null);
    409 ``no_template`` for a hearing with none. A stored decision that is not issued: the document built from the
    hearing's data with the stored edits and quotes, under the stored template pin, with the effective state. An issued
    one: its locked snapshot, which still reads when the pinned template is no longer available."""
    row = decision_row(session, record.id)
    if row is not None and row.status == ISSUED:
        return _issued_document(session, row, with_layout=with_layout)
    built = _build(session, record, user, jurisdiction, row, with_layout=with_layout)
    return _with_state(session, built, row) if row is not None else built.document


@dataclass(frozen=True)
class FileSource:
    """What the Word file is made from: the document (an issued one from its snapshot), the template file's bytes and the
    case reference that names the file (D41: the hearing's one case reference)."""

    document: DecisionDocument
    template_file: bytes
    case_reference: str | None


def _case_reference(session: Session, record: hearings.HearingRecord, fallback: str | None) -> str | None:
    shown = hearings.hearing_case_reference(
        record.metadata.get("case_reference"), hearings.days_of(session, record.id, transcripts=False)
    )
    return shown.strip() if isinstance(shown, str) and shown.strip() else fallback


def file_source(
    session: Session, record: hearings.HearingRecord, user: AuthenticatedUser, jurisdiction: ActiveJurisdiction
) -> FileSource:
    """The inputs of the decision's Word file (``documents/decision_docx.render_decision_docx``): the issued snapshot and
    its pinned template file (409 ``template_file_missing`` when that file is gone), or the document built now from the
    hearing's data, with no layout (a template too large to show can still be downloaded). Always available, complete or
    not (DIAAT-544 AC 6.1.1). Writes nothing."""
    row = decision_row(session, record.id)
    if row is not None and row.status == ISSUED:
        document = _issued_document(session, row, with_layout=False)
        locked = _version_row(session, row.id, row.version)
        assert locked is not None
        content = setting_history.file_of(session, locked.snapshot["template"]["sha256"])
        if content is None:
            raise Refused(409, TEMPLATE_FILE_MISSING, "The template file could not be read.")
        return FileSource(document, content, _case_reference(session, record, None))
    built = _build(session, record, user, jurisdiction, row, with_layout=False)
    document = _with_state(session, built, row) if row is not None else built.document
    assert built.template.content is not None
    fallback = case_reference_of(built.fields, built.inputs.values)
    return FileSource(document, built.template.content, _case_reference(session, record, fallback))


# --- writing -------------------------------------------------------------------------------------------------------------


def _make_durable(session: Session, hearing_id: UUID, now: datetime) -> None:
    """The hearing holds the judge's decision now: deleting its last recording day must never delete it (D4, principle 4).
    It never reverts. Counts as activity (``touch_activity``)."""
    session.execute(
        sa_update(Hearing).where(col(Hearing.id) == hearing_id, col(Hearing.durable).is_(False)).values(durable=True)
    )
    hearings.touch_activity(session, hearing_id, now)


def start_decision(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
) -> tuple[DecisionDocument, bool]:
    """Idempotent create from the live document: version 1, "Draft started from “<template name>”" (the template's name,
    never a judge's text). The decision keeps the template version the hearing started with (DIAAT-539 AC 1.3.2). A
    hearing with no template has no decision (409 ``no_template``, DIAAT-539 AC 4.1.1). Returns the document and whether
    it was made now. The first decision makes the hearing durable. Two requests at once make one row (the key is unique)."""
    existing = decision_row(session, record.id)
    if existing is not None:
        return read_decision(session, record, user, jurisdiction), False
    built = _build(session, record, user, jurisdiction, None)
    now = _now()
    row, version = _started(built, record, user, jurisdiction, now)
    try:
        session.add(row)
        session.flush()  # the unique hearing_id is checked here, so this is where a request that lost the race fails
        session.add(version)
        _make_durable(session, record.id, now)
        session.commit()
    except IntegrityError:
        # Another request made it first (or the hearing was deleted meanwhile): the one that is there is the answer.
        session.rollback()
        if decision_row(session, record.id) is None:
            raise Refused(404, "hearing_not_found", "Hearing not found") from None
        return read_decision(session, record, user, jurisdiction), False
    session.refresh(row)
    return _with_state(session, built, row), True


def _started(
    built: Built,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    now: datetime,
) -> tuple[HearingDecision, HearingDecisionVersion]:
    """The row and its version 1 for a decision started from ``built`` (the live document, no edits): not yet added."""
    row = HearingDecision(
        hearing_id=record.id,
        user_id=user.id,
        jurisdiction_id=jurisdiction.id,
        template_id=built.template.id,
        template_revision=built.template.revision,
        status=DRAFT,
        version=1,
        revision=1,
        gap_count=len(built.document.gaps),
        edits={},
        quotes=[],
        created_datetime=now,
        updated_datetime=now,
    )
    version = HearingDecisionVersion(
        decision_id=row.id,
        number=1,
        created_datetime=now,
        user_id=user.id,
        kind=KIND_STARTED,
        summary=[f"Draft started from “{built.template.name}”"],
        locked=False,
        snapshot=_snapshot(built, {}, []),
        content_hash=built.hash,
    )
    return row, version


@dataclass(frozen=True)
class StatusChange:
    """What ``set_status`` did: the document as it now stands, whether anything was written, and the audit row's action and
    controlled detail (None when nothing is audited)."""

    document: DecisionDocument
    written: bool
    audit_action: str | None = None
    audit_detail: dict[str, Any] = field(default_factory=dict)


def _changed(session: Session, record, user, jurisdiction) -> Refused:
    document = read_decision(session, record, user, jurisdiction)
    return Refused(409, DECISION_CHANGED, "This decision changed since you opened it.", document=document)


def _follow_template_pin(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision,
) -> tuple[list[str], tuple[UUID, str] | None]:
    """A judge who changed the hearing's template since the decision was started moves the decision's pin at the next write
    (DIAAT-539: the version line "Changed template"). Returns the lines to add to that write's version and the new pin
    (None when it has not moved); the row is not changed here, the transition writes the pin."""
    if record.template_id is None or record.template_revision is None:
        return [], None
    if (record.template_id, record.template_revision) == (row.template_id, row.template_revision):
        return [], None
    template = _template_of(session, jurisdiction, user, record.template_id, record.template_revision)
    return [LINE_TEMPLATE_CHANGED], (template.id, template.revision)


def set_status(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    to: str,
    version: int,
) -> StatusChange:
    """The one rule for the status, applied on the server whichever route asked (the Decision tab, the header, a list row,
    a bulk action). ``version`` is the one the caller read: a stale one is 409 ``decision_changed`` with the current
    document, and nothing is written.

    * ``ready``: needs the document to have no gaps, else 409 ``decision_not_ready`` with them. Already effectively ready
      is a no-op. An issued decision is 409 ``decision_issued`` (make a new version: ``draft``).
    * ``issued``: needs the effective state ``ready`` (409 ``decision_not_ready``) and the pinned template file to be
      retrievable (409 ``template_file_missing``, D32). Writes a locked version. Already issued is a no-op.
    * A ``ready`` or ``issued`` request on a decision whose hearing has moved to another template version moves the pin
      (a version, "Changed template") and is 409 ``decision_changed`` with the document under the new template, so the
      judge reads what they are about to mark (BD-decision-5-11).
    * ``draft``: from ``ready`` (or a ready that has since changed) clears the ready mark ("Back to draft"); it needs no
      template, so it works whatever became of it (BD-decision-5-6); from
      ``issued`` it is the reopen: a new unlocked version N+1 that is a copy of the issued snapshot, and the issued
      version stays exactly as it was; from a draft it is a no-op.

    404 ``no_decision`` when the hearing has no stored decision (``PUT`` makes it). The row is read under a lock and
    written by a compare-and-set on ``version``; the ORM instance is never changed, so nothing is flushed before it."""
    row = decision_row(session, record.id, lock=True)
    if row is None:
        raise Refused(404, NO_DECISION, "This hearing has no stored decision yet.")
    if version != row.revision:
        session.rollback()
        raise _changed(session, record, user, jurisdiction)
    was = row.status
    if was == ISSUED and to == ISSUED:
        return StatusChange(_issued_document(session, row), written=False)
    if was == ISSUED and to == READY:
        raise Refused(409, DECISION_ISSUED_CODE, "This decision is issued. Make a new version to change it.")

    now = _now()
    action: str | None = None
    locked = False
    pin_moved_only = False
    built: Built | None = None
    fallback: DecisionDocument | None = None
    if was == ISSUED:
        # The reopen: a draft copy of the issued snapshot. Nothing is built, so it works whatever became of the template.
        issued = _version_row(session, row.id, row.version)
        assert issued is not None
        snapshot = copy.deepcopy(issued.snapshot)
        fallback = DecisionDocument.model_validate(snapshot["document"]).model_copy(
            update={"layout": [], "state": DRAFT}
        )
        values: dict[str, Any] = {
            "status": DRAFT,
            "ready_hash": None,
            "issued_at": None,
            "gap_count": len(fallback.gaps),
            "edits": copy.deepcopy(snapshot["edits"]),
            "quotes": copy.deepcopy(snapshot["quotes"]),
        }
        kind, lines, current_hash, action = KIND_REOPENED, [LINE_REOPENED], issued.content_hash, DECISION_REOPENED
    else:
        pin = None
        # Read before the document is built, so the build sees this revision or a later one: a ready mark records it, and
        # a save that lands meanwhile has another revision, so the list reads it as drafting (``_listed_state``).
        checked = _workspace_revision(session, row.hearing_id) if to == READY else None
        try:
            lines, pin = _follow_template_pin(session, record, user, jurisdiction, row)
            built = _build(session, record, user, jurisdiction, row, pin=pin)
        except Refused as refused:
            if not (was == READY and to == DRAFT and refused.code == TEMPLATE_NOT_AVAILABLE):
                raise
        if built is None:
            # Back to draft from a ready decision whose template is no longer available (BD-decision-5-6): it does not
            # need the template. The ready mark is cleared, the last gap count and the last version's content are kept.
            previous = _version_row(session, row.id, row.version)
            assert previous is not None
            snapshot = copy.deepcopy(previous.snapshot)
            fallback = DecisionDocument.model_validate(snapshot["document"]).model_copy(
                update={"layout": [], "state": DRAFT}
            )
            values = {"status": DRAFT, "ready_hash": None}
            kind, lines, current_hash = KIND_DRAFT, [LINE_DRAFT], previous.content_hash
        else:
            gaps = built.document.gaps
            effective = effective_state(was, row.ready_hash, built.hash)
            values = {"gap_count": len(gaps)}
            if pin is not None:
                values.update(template_id=pin[0], template_revision=pin[1])
            if pin is not None and to in (READY, ISSUED):
                # The hearing's template has moved since the judge last saw this decision: they must not mark ready, or issue, a
                # document they never saw. The pin moves now (a version, "Changed template", the status as it was), and the
                # answer is 409 ``decision_changed`` with the document under the new template, to read before marking (BD-decision-5-11).
                pin_moved_only = True
                kind = KIND_DRAFT
            elif to == READY:
                if gaps:
                    session.rollback()
                    raise Refused(
                        409,
                        DECISION_NOT_READY,
                        "Fill in what is missing before marking this decision ready.",
                        gaps=list(gaps),
                    )
                if effective == READY and not lines:
                    # Already ready. A workspace save that changed nothing may have come after the ready mark, and the
                    # list reads that as drafting (``_listed_state``): marking ready again records the revision checked
                    # now, so the list says ready again. Nothing else changes: no version, and the concurrency token stays.
                    # Either part out of date (a write since, an older pod's mark among them, moved the decision on): both
                    # are recorded again, for the decision as it is now (this records no write of its own).
                    # The answer is made while the row is still held: read after the commit, it could pair this text
                    # with the token of a save another tab made since, and the page would then overwrite that save.
                    document = _with_state(session, built, row)
                    if checked != row.ready_workspace_revision or row.ready_workspace_mark != row.revision:
                        session.execute(
                            sa_update(HearingDecision)
                            .where(col(HearingDecision.id) == row.id)
                            .values(ready_workspace_revision=checked, ready_workspace_mark=row.revision)
                        )
                        session.commit()
                    return StatusChange(document, written=False)
                values.update(
                    status=READY,
                    ready_hash=built.hash,
                    ready_workspace_revision=checked,
                    # The revision this write leaves (``_write_version`` raises it by one).
                    ready_workspace_mark=row.revision + 1,
                )
                kind, lines, action = KIND_READY, [*lines, LINE_READY], DECISION_READY
            elif to == ISSUED:
                if effective != READY or gaps:
                    session.rollback()
                    raise Refused(
                        409, DECISION_NOT_READY, "Mark this decision as ready before issuing it.", gaps=list(gaps)
                    )
                if setting_history.file_of(session, built.template.sha256) is None:
                    session.rollback()
                    raise Refused(409, TEMPLATE_FILE_MISSING, "The template file could not be read.")
                values.update(status=ISSUED, ready_hash=built.hash, issued_at=now)
                kind, lines, locked, action = KIND_ISSUED, [*lines, LINE_ISSUED], True, DECISION_ISSUED
            else:  # draft, from ready or draft
                if was == DRAFT and not lines:
                    return StatusChange(_with_state(session, built, row), written=False)
                values.update(status=DRAFT, ready_hash=None)
                kind, lines = KIND_DRAFT, [*lines, LINE_DRAFT]
            current_hash = built.hash
            snapshot = _snapshot(built, row.edits or {}, row.quotes or [])

    if kind in (KIND_REOPENED, KIND_ISSUED):
        # A version of its own: the issued one (locked), or the reopen's draft copy of it, so the issued one is kept.
        _add_version(session, record, user, jurisdiction, row, values, kind, lines, locked, snapshot, current_hash, now)
    else:
        # Ready, back to draft, a template move: written into the working version; with none, a version only if the
        # content changed (no version is made for a status alone).
        _write_version(
            session,
            record,
            user,
            jurisdiction,
            row,
            values=values,
            kind=kind,
            lines=lines,
            snapshot=snapshot,
            content_hash_=current_hash,
            now=now,
            only_if_changed=True,
        )
    if pin_moved_only:
        raise _changed(session, record, user, jurisdiction)
    session.refresh(row)
    if built is None:
        assert fallback is not None
        document = _document_after_reopen(session, record, user, jurisdiction, row, fallback)
    elif row.status == ISSUED:
        document = _issued_document(session, row)
    else:
        document = _with_state(session, built, row)
    detail = {"from": was, "to": row.status, "version": row.version, "gap_count": row.gap_count}
    return StatusChange(document, written=True, audit_action=action, audit_detail=detail)


def _add_version(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision,
    values: dict[str, Any],
    kind: str,
    lines: list[str],
    locked: bool,
    snapshot: dict[str, Any],
    content_hash_: str,
    now: datetime,
) -> None:
    """Compare and set the row on the ``revision`` that was read and add version N+1 (an issue or a reopen), in one
    transaction. A lost race is 409 ``decision_changed``."""
    expected = row.version
    token = row.revision
    updated = session.execute(
        sa_update(HearingDecision)
        .where(col(HearingDecision.id) == row.id, col(HearingDecision.revision) == token)
        .values(version=expected + 1, revision=token + 1, updated_datetime=now, **values)
    )
    if updated.rowcount != 1:
        session.rollback()
        raise _changed(session, record, user, jurisdiction)
    try:
        # Everything that can meet the unique (decision_id, number) is inside the try: the add is flushed by the next
        # statement (autoflush), not only by the commit.
        session.add(
            HearingDecisionVersion(
                decision_id=row.id,
                number=expected + 1,
                created_datetime=now,
                user_id=user.id,
                kind=kind,
                summary=lines,
                locked=locked,
                snapshot=snapshot,
                content_hash=content_hash_,
            )
        )
        _make_durable(session, record.id, now)
        session.commit()
    except IntegrityError:  # the version's number was taken by a write that got in between
        session.rollback()
        raise _changed(session, record, user, jurisdiction) from None


def _document_after_reopen(session, record, user, jurisdiction, row, fallback: DecisionDocument) -> DecisionDocument:
    """The document a reopened decision reads as: built from the hearing's data like any draft; if that cannot be (the
    template is not available now), the copy of the issued version, as a draft, so the reopen still answers."""
    try:
        return read_decision(session, record, user, jurisdiction)
    except Refused:
        # Also used after back-to-draft and an edit reset, so the flag is read, not assumed (DIAAT-542).
        return fallback.model_copy(
            update={
                "version": row.revision,
                "saved_at": _iso(row.updated_datetime),
                "issued_at": None,
                "has_issued_version": _has_issued_version(session, row),
            }
        )


def audit_status(user: AuthenticatedUser, hearing_id: UUID, change: StatusChange) -> None:
    """The audit row of a transition that wrote one: ``decision.ready``, ``decision.issue`` or ``decision.reopen`` on the
    hearing, with ``from``, ``to``, ``version`` and ``gap_count`` (controlled values only). Fail-open, as the live
    judge-data actions are (``audited``): an audit outage must not stop a judge issuing a decision. Security confirms
    (spec section 5, item 5); ``stage_audit`` in ``set_status``'s transaction is the fail-closed alternative."""
    if change.audit_action is None:
        return
    record_audit(
        change.audit_action,
        actor_id=user.id,
        outcome=SUCCESS,
        object_type="hearing",
        object_id=hearing_id,
        detail=change.audit_detail,
    )


# --- the judge's edits to a box (decision-6) -----------------------------------------------------------------------------


@dataclass(frozen=True)
class EditChange:
    """What ``save_edit`` or ``reset_edit`` did: the document as it now stands and whether anything was written (a save of
    the words the box already has, and a reset of a box with no edit, write nothing)."""

    document: DecisionDocument
    written: bool


def check_paragraphs(paragraphs: list[str]) -> list[str]:
    """The paragraphs of a save, checked and with their line endings made ``\\n`` (the derived paragraphs use ``\\n``, so
    equal words compare equal). 422 ``too_long`` over 500 paragraphs, 50,000 characters in one or 200,000 in all; 422
    ``invalid_text`` for a character no stored text can hold (NUL, a lone surrogate). The text is plain: it is stored and
    returned as text and never read as markup."""
    if (
        len(paragraphs) > MAX_PARAGRAPHS
        or any(len(p) > MAX_PARAGRAPH_CHARS for p in paragraphs)
        or sum(len(p) for p in paragraphs) > MAX_EDIT_CHARS
    ):
        raise Refused(
            422,
            TOO_LONG,
            f"This box is too long to save: at most {MAX_PARAGRAPHS} paragraphs, {MAX_PARAGRAPH_CHARS:,} characters in "
            f"a paragraph and {MAX_EDIT_CHARS:,} in all.",
        )
    for p in paragraphs:
        try:
            p.encode("utf-8")
        except UnicodeEncodeError:
            raise Refused(422, INVALID_TEXT, "The text has a character that cannot be saved.") from None
        if "\x00" in p:
            raise Refused(422, INVALID_TEXT, "The text has a character that cannot be saved.")
    return [p.replace("\r\n", "\n").replace("\r", "\n") for p in paragraphs]


def _current_paragraphs(block: Any) -> list[Paragraph]:
    """What the box prints now, as the words a judge edits: a gap's marker is not words (it is a placeholder). The quotes
    under a box are part of what it prints and of what the judge edits (DA-15)."""
    if block.state in ("gap", "empty_dictated"):
        return list(block.paragraphs[1:])
    return list(block.paragraphs)


def _submitted_texts(block: Any, texts: list[str]) -> list[str]:
    """The paragraphs a client sent, without what is not the judge's: the placeholder of a gap (a client that sends the
    box back unchanged would otherwise store ``[Evidence: nothing dictated yet]`` as the judge's words) and blank
    paragraphs at the end (an Enter at the end of the box). Nothing in the box is a gap marker once it has words."""
    kept = list(texts)
    if block.state in ("gap", "empty_dictated") and block.paragraphs:
        marker = block.paragraphs[0].text
        kept = [t for t in kept if t != marker]
    while kept and not kept[-1].strip():
        kept.pop()
    return kept


def _edited_paragraphs(current: list[Paragraph], texts: list[str]) -> list[Paragraph]:
    """The paragraphs a save makes (DA-10). Paragraph ``i`` whose text equals the current paragraph ``i`` is kept as it is
    (runs, label, indent); any other is plain text that keeps paragraph ``i``'s label and indent if it had them. A
    paragraph inserted in the middle shifts the labels of those after it (accepted; BD-decision-6-3)."""
    made: list[Paragraph] = []
    for i, text in enumerate(texts):
        before = current[i] if i < len(current) else None
        if before is not None and before.text == text:
            made.append(before)
        else:
            made.append(
                Paragraph(
                    text=text,
                    label=before.label if before else None,
                    left_indent_pt=before.left_indent_pt if before else None,
                )
            )
    return made


def _edit_for(
    built: Built, tag: str, clean: list[str], earlier: Any, moment: datetime, *, inline: bool = True
) -> dict[str, Any] | None:
    """The stored edit that makes box ``tag`` of ``built`` print ``clean`` (the words a judge saves, or a restore puts
    back). ``None`` when they are the words the box's sources give: the box follows its sources again, as after a reset,
    rather than staying "edited" with nothing different to see. The edit keeps ``base_hash`` (the words the sources gave
    when the box was first edited, DA-11) from ``earlier``, the box's edit before, if it had one.

    ``inline=False`` (a restore): ``clean`` is the box's own words only, and the quotes under the box stay quotes,
    printed under it as before; they are never taken into the edit."""
    current = _current_paragraphs(built.document.blocks[tag])
    own = current[: len(current) - len(built.extras.get(tag, []))]  # what the box prints without the quotes under it
    derived_texts = [p.text for p in built.derived[tag]] if tag in built.derived else [p.text for p in own]
    quoted = built.quoted.get(tag, [])
    quote_texts = [decision_preview.quote_text(q) for q in built.document.quotes if q.id in quoted]
    if not inline:
        # A box with no edit prints its sources' words as its own: those words back are no edit either (a quote placed
        # elsewhere since a template change leaves the box's printed text different, but not its own words).
        if clean == derived_texts:
            return None
        base = earlier.get("base_hash") if isinstance(earlier, dict) and earlier.get("base_hash") else None
        return {
            "paragraphs": [p.model_dump(mode="json") for p in _edited_paragraphs(own, clean)],
            "edited_at": _iso(moment),
            "base_hash": base or derived_hash(derived_texts),
        }
    if tag in built.derived and clean == [*derived_texts, *quote_texts]:
        return None
    made = _edited_paragraphs(current, clean)
    base = earlier.get("base_hash") if isinstance(earlier, dict) and earlier.get("base_hash") else None
    edit: dict[str, Any] = {
        "paragraphs": [p.model_dump(mode="json") for p in made],
        "edited_at": _iso(moment),
        "base_hash": base or derived_hash(derived_texts),
    }
    if quoted:
        # The judge saw every quote of this box in the text they saved, so what is left of them is theirs now: the
        # quotes are not printed under the box again (DA-15, BD-decision-8-3).
        edit["quotes_inline"] = list(quoted)
    return edit


def _working(session: Session, row: HearingDecision) -> HearingDecisionVersion | None:
    """The working version a save is written into: the newest version, unless it is kept (started, created by the judge,
    issued). Read afresh, so a version the judge has just created is seen as kept."""
    newest = session.exec(
        select(HearingDecisionVersion)
        .where(col(HearingDecisionVersion.decision_id) == row.id, col(HearingDecisionVersion.number) == row.version)
        .execution_options(populate_existing=True)
    ).first()
    if newest is None or newest.locked or newest.kind in KEPT_KINDS:
        return None
    return newest


_EDITED_PREFIX, _RESET_PREFIX = "Edited “", "Reset “"
# A working version's snapshot key: the tags of the boxes whose "Edited" line an event left out (a quote taken out of a
# box's text changes its edit, and the event's own line says what happened), so the comparison made again leaves it out
# too. Tags, not labels: two boxes may share a label, and another box's edit must still be said.
QUIET_EDITS = "quiet_edits"
# A working version's snapshot key: the tags of the boxes reset to the filled-in text in it, whose plain "Reset" line the
# comparison would make again (by tag: another box with the same label may have been reset otherwise).
RESET_TO_SOURCE = "reset_to_source"


def _quieted(entries: list[tuple[str | None, str]], lines: list[str]) -> set[str]:
    """The boxes whose "Edited" line in ``entries`` this save's ``lines`` left out."""
    return {tag for tag, line in entries if tag and line.startswith(_EDITED_PREFIX) and line not in lines}


def _joined_lines(
    session: Session,
    row: HearingDecision,
    working: HearingDecisionVersion,
    lines: list[str],
    snapshot: dict[str, Any],
) -> list[str]:
    """The lines of the working version once a save is written into it: the event lines it has and this save's (a quote,
    a status, a restore, a reset to the filled-in text: what no comparison makes), then what changed since the version
    before it, made again from the two snapshots (so a box dictated twice says its last count once). ``lines`` were made
    against the working version's snapshot. The rules the events apply to the comparison are kept: an "Edited" line an
    event left out stays out (``QUIET_EDITS``, written into ``snapshot``), and a box's "Reset “L”" is not said again after
    "Reset “L” to the filled-in text" (``RESET_TO_SOURCE``: by the box's tag, as two boxes may share a label)."""
    before = _version_row(session, row.id, working.number - 1)
    base = before.snapshot if before is not None else None
    step_entries = decision_changes.summary_entries(working.snapshot, snapshot)
    step = [line for _tag, line in step_entries]
    content_entries = decision_changes.summary_entries(base, snapshot)
    old_content = set(decision_changes.summary_lines(base, working.snapshot))
    events = [str(line) for line in (working.summary or []) if str(line) not in old_content]
    events += [line for line in lines if line not in step]
    quiet = set((working.snapshot or {}).get(QUIET_EDITS) or [])
    quiet |= _quieted(step_entries, lines)
    # A box this save says it edited is said again.
    said = {line for line in lines if line.startswith(_EDITED_PREFIX)}
    quiet -= {tag for tag, line in [*step_entries, *content_entries] if tag and line in said}
    snapshot[QUIET_EDITS] = sorted(quiet)
    reset_to_source = set((working.snapshot or {}).get(RESET_TO_SOURCE) or []) | set(
        snapshot.get(RESET_TO_SOURCE) or []
    )
    if reset_to_source:
        snapshot[RESET_TO_SOURCE] = sorted(reset_to_source)
    content = [
        line
        for tag, line in content_entries
        if not (line.startswith(_EDITED_PREFIX) and tag in quiet)
        and not (line.startswith(_RESET_PREFIX) and tag in reset_to_source)
    ]
    if any(line.startswith(LINE_TEMPLATE_CHANGED) for line in content):
        events = [line for line in events if line != LINE_TEMPLATE_CHANGED]  # the comparison names the change itself
    joined: list[str] = []
    for line in [*events, *content]:
        if line not in joined:
            joined.append(line)
    # Nothing left to say (the box's words were put back as they were): this save's own line says what it did.
    return joined or list(lines)


# The document's own record of when and by which save it was read: not what it says.
_READ_FIELDS = ("version", "saved_at", "issued_at", "state", "has_issued_version", "view")


def _what_it_holds(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """A snapshot without the document's read fields, to compare what two snapshots hold."""
    held = {k: v for k, v in (snapshot or {}).items() if k not in (QUIET_EDITS, RESET_TO_SOURCE)}
    held["document"] = {k: v for k, v in (held.get("document") or {}).items() if k not in _READ_FIELDS}
    return held


def _same_content(version: HearingDecisionVersion | None, snapshot: dict[str, Any], content_hash_: str) -> bool:
    """Whether ``version`` holds this content: the same hash and the same template (the hash has the template's revision,
    not which template, so a move between two alike is still a change)."""
    if version is None or version.content_hash != content_hash_:
        return False
    pinned = (version.snapshot or {}).get("template") or {}
    return str(pinned.get("id")) == str(snapshot["template"]["id"])


def _write_version(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision,
    *,
    values: dict[str, Any],
    kind: str,
    lines: list[str],
    snapshot: dict[str, Any],
    content_hash_: str,
    now: datetime,
    new_version: bool = False,
    only_if_changed: bool = False,
) -> None:
    """Compare and set the row on the ``revision`` that was read, then write the version and commit. The save is written
    into the working version (``_working``: its snapshot, hash, time and lines); with none, or with ``new_version`` (a
    restore: a version of its own, so what was there before stays in the list), a version is added. With ``only_if_changed`` (a status change) and no working
    version, a version is added only if the content differs from the newest one. The working version is chosen after the
    row is locked by the compare, so a version the judge creates meanwhile is never written into. Every write raises
    ``revision``, so a tab that read before it is refused; a lost race is 409 ``decision_changed``."""
    expected = row.version
    token = row.revision
    if (
        values.get("status", row.status) == READY
        and "ready_workspace_mark" not in values
        and row.ready_workspace_mark is not None
        and row.ready_workspace_mark == token
    ):
        # Still ready after this write (a reset that prints the same words, a template move): the workspace revision the
        # ready mark checked still stands, so the mark moves on with the decision's revision, or the list would stop
        # trusting it (``decision_summaries``) and fall back to times that miss a Details save made before this write.
        values = {**values, "ready_workspace_mark": token + 1}
    updated = session.execute(
        sa_update(HearingDecision)
        .where(col(HearingDecision.id) == row.id, col(HearingDecision.revision) == token)
        .values(revision=token + 1, updated_datetime=now, **values)
    )
    if updated.rowcount != 1:
        session.rollback()
        raise _changed(session, record, user, jurisdiction)
    try:
        working = None if new_version else _working(session, row)
        if working is not None:
            working.summary = _joined_lines(session, row, working, lines, snapshot)
            working.snapshot, working.content_hash, working.created_datetime = snapshot, content_hash_, now
            session.add(working)
        else:
            newest = _version_row(session, row.id, expected)
            if not (only_if_changed and _same_content(newest, snapshot, content_hash_)):
                # A new working version: the "Edited" lines this save's event left out stay out of it (``_joined_lines``).
                quiet = _quieted(
                    decision_changes.summary_entries(newest.snapshot if newest is not None else None, snapshot), lines
                )
                if quiet:
                    snapshot = {**snapshot, QUIET_EDITS: sorted(quiet)}
                session.execute(
                    sa_update(HearingDecision).where(col(HearingDecision.id) == row.id).values(version=expected + 1)
                )
                session.add(
                    HearingDecisionVersion(
                        decision_id=row.id,
                        number=expected + 1,
                        created_datetime=now,
                        user_id=user.id,
                        kind=kind,
                        summary=lines,
                        locked=False,
                        snapshot=snapshot,
                        content_hash=content_hash_,
                    )
                )
        _make_durable(session, record.id, now)
        session.commit()
    except IntegrityError:  # the version's number was taken by a write that got in between
        session.rollback()
        raise _changed(session, record, user, jurisdiction) from None


def _move_pin_and_refuse(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision,
    pin: tuple[UUID, str],
    now: datetime,
) -> Refused:
    """The hearing's template has moved since the judge last saw this decision (BD-decision-5-11): an edit made on the
    document under the old one must not be filed under the new one unseen. The pin moves now (a version, the lines saying
    so) and the answer is 409 ``decision_changed`` with the document under the new template; the judge's text is not
    lost, the client still holds it (decision-17: Keep my version sends it again against the new version)."""
    built = _build(session, record, user, jurisdiction, row, pin=pin)
    previous = _version_row(session, row.id, row.version)
    assert previous is not None
    snapshot = _snapshot(built, row.edits or {}, row.quotes or [])
    lines = decision_changes.summary_lines(previous.snapshot, snapshot) or [LINE_TEMPLATE_CHANGED]
    _write_version(
        session,
        record,
        user,
        jurisdiction,
        row,
        values={"template_id": pin[0], "template_revision": pin[1], "gap_count": len(built.document.gaps)},
        kind=KIND_DRAFT,
        lines=lines,
        snapshot=snapshot,
        content_hash_=built.hash,
        now=now,
    )
    return _changed(session, record, user, jurisdiction)


def _refuse_if_pin_moved(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision,
    now: datetime,
) -> None:
    """Called only when a write is going to happen: if the hearing's template has moved since the decision was last
    written, the pin moves now and the answer is 409 ``decision_changed`` (``_move_pin_and_refuse``). A request that would
    write nothing (a reset of a box with no edit, a save of the words a box already has, a box that cannot be edited) never
    gets here, so it never writes a version."""
    _lines, pin = _follow_template_pin(session, record, user, jurisdiction, row)
    if pin is not None:
        raise _move_pin_and_refuse(session, record, user, jurisdiction, row, pin, now)


def _open_for_edit(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    version: int | None,
) -> HearingDecision | None:
    """The decision's row under a lock, ready to take an edit: ``None`` when there is none yet (the caller decides whether
    that is allowed). 409 ``decision_issued`` for an issued one (make a new version first); 409 ``decision_changed`` for a
    ``version`` (the row's ``revision``) that is not the current one, or none sent for a decision that exists. A moved
    template pin is dealt with later, by ``_refuse_if_pin_moved``, once a write is certain."""
    row = decision_row(session, record.id, lock=True)
    if row is None:
        return None
    if row.status == ISSUED:
        session.rollback()
        raise Refused(409, DECISION_ISSUED_CODE, "This decision is issued. Make a new version to change it.")
    if version is None or version != row.revision:
        session.rollback()
        raise _changed(session, record, user, jurisdiction)
    return row


def _build_or_follow_pin(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision | None,
    now: datetime,
) -> Built:
    """``_build`` under the decision's pin. If that template cannot be used any more and the hearing's template has moved,
    the move is shown first (the 409 of ``_refuse_if_pin_moved``) rather than a 404 the judge cannot act on."""
    try:
        return _build(session, record, user, jurisdiction, row)
    except Refused as refused:
        if row is not None and refused.code == TEMPLATE_NOT_AVAILABLE:
            _refuse_if_pin_moved(session, record, user, jurisdiction, row, now)
        raise


def _not_editable() -> Refused:
    return Refused(409, NOT_EDITABLE, "This box cannot be edited here. Change its answer instead.")


def save_edit(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    tag: str,
    paragraphs: list[str],
    version: int | None,
    *,
    now: datetime | None = None,
) -> EditChange:
    """Save the judge's paragraphs for one box (``PUT /{h}/blocks/{tag}``, DIAAT-539 AC 1.2.1 and 1.2.2, DA-10 to DA-12).

    The box must exist and be editable (a dictated, written, from-a-list or same-as box: 409 ``not_editable``); an issued
    decision refuses (409 ``decision_issued``). ``version`` is the one the caller read: ``None`` is allowed only when
    nothing is stored yet, and the first edit then creates the decision (version 1 "Draft started", then this edit as
    version 2); a stale one is 409 ``decision_changed`` with the current document and nothing is written.

    Paragraph ``i`` that equals the current paragraph ``i`` is kept as it is; any other becomes plain text that keeps its
    label and indent (``_edited_paragraphs``). Saving the words the box already has writes nothing. The stored edit keeps
    ``base_hash``, the hash of the words the box's sources gave when it was first edited, so a read can say the source has
    changed since (``source_changed``, DA-11); it is kept across later saves, so the notice stays until the box is reset.

    The save is written into the working version (``_write_version``); it adds a version only when there is none (the
    newest is kept: started, created by the judge or issued). A decision marked ready
    whose content now differs goes back to draft. Nothing the judge wrote is logged or audited."""
    texts = check_paragraphs(paragraphs)
    moment = now or _now()
    row = _open_for_edit(session, record, user, jurisdiction, version)
    if row is None and version is not None:
        raise Refused(404, NO_DECISION, "This hearing has no stored decision yet.")
    built = _build_or_follow_pin(session, record, user, jurisdiction, row, moment)
    block = built.document.blocks.get(tag)
    if block is None or not block.editable:
        raise _not_editable()
    current = _current_paragraphs(block)
    clean = _submitted_texts(block, texts)
    if clean == [p.text for p in current]:
        session.rollback()
        return EditChange(_with_state(session, built, row) if row is not None else built.document, written=False)

    if row is not None:  # a write is certain now: a template that has moved is shown first
        _refuse_if_pin_moved(session, record, user, jurisdiction, row, moment)
    stored = dict(row.edits or {}) if row is not None else {}
    edit = _edit_for(built, tag, clean, stored.get(tag), moment)
    returned_to_source = edit is None
    if edit is None:
        stored.pop(tag, None)
    else:
        stored[tag] = edit
    after = _build(session, record, user, jurisdiction, row, edits=stored)
    snapshot = _snapshot(after, stored, (row.quotes if row is not None else None) or [])
    gap_count = len(after.document.gaps)

    if row is None:
        return _create_with_edit(
            session, record, user, jurisdiction, built, after, stored, snapshot, block.label, moment
        )

    base_version = _version_row(session, row.id, row.version)
    assert base_version is not None
    lines = decision_changes.summary_lines(base_version.snapshot, snapshot) or [
        decision_changes.reset_line(block.label) if returned_to_source else decision_changes.edited_line(block.label)
    ]
    values: dict[str, Any] = {"edits": stored, "gap_count": gap_count}
    if row.status == READY and after.hash != row.ready_hash:
        values.update(status=DRAFT, ready_hash=None)
    _write_version(
        session,
        record,
        user,
        jurisdiction,
        row,
        values=values,
        kind=KIND_EDIT,
        lines=lines,
        snapshot=snapshot,
        content_hash_=after.hash,
        now=moment,
    )
    session.refresh(row)
    return EditChange(_with_state(session, after, row), written=True)


def _create_with_edit(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    live: Built,
    after: Built,
    stored: dict[str, Any],
    snapshot: dict[str, Any],
    label: str,
    now: datetime,
) -> EditChange:
    """The first edit of a hearing with no stored decision: the decision is started from the live document (version 1) and
    the edit is version 2, in one transaction. Two first requests at once make one decision: the one that loses is 409
    ``decision_changed`` with the decision that is there (its caller held ``version`` null, so it never saw it)."""
    document = _create_second_version(
        session,
        record,
        user,
        jurisdiction,
        live,
        after,
        snapshot,
        KIND_EDIT,
        lambda first: decision_changes.summary_lines(first, snapshot) or [decision_changes.edited_line(label)],
        now,
        edits=stored,
        quotes=[],
    )
    return EditChange(document, written=True)


def _create_second_version(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    live: Built,
    after: Built,
    snapshot: dict[str, Any],
    kind: str,
    lines_after: Callable[[dict[str, Any]], list[str]],
    now: datetime,
    *,
    edits: dict[str, Any],
    quotes: list[Any],
) -> DecisionDocument:
    """A decision made by a first write other than ``PUT`` (an edit, a quote): started from the live document as version 1
    and the write as version 2 (``kind``; ``lines_after`` makes its lines from version 1's snapshot), in one transaction.
    Answers the document as it now stands. A lost race for the row is 409 ``decision_changed`` with the one that is there."""
    row, first = _started(live, record, user, jurisdiction, now)
    row.version, row.revision, row.edits, row.quotes, row.gap_count = 2, 2, edits, quotes, len(after.document.gaps)
    second = HearingDecisionVersion(
        decision_id=row.id,
        number=2,
        created_datetime=now,
        user_id=user.id,
        kind=kind,
        summary=lines_after(first.snapshot),
        locked=False,
        snapshot=snapshot,
        content_hash=after.hash,
    )
    try:
        session.add(row)
        session.flush()  # the unique hearing_id is checked here
        session.add(first)
        session.add(second)
        _make_durable(session, record.id, now)
        session.commit()
    except IntegrityError:
        session.rollback()
        if decision_row(session, record.id) is None:
            raise Refused(404, "hearing_not_found", "Hearing not found") from None
        raise _changed(session, record, user, jurisdiction) from None
    session.refresh(row)
    return _with_state(session, after, row)


def reset_edit(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    tag: str,
    version: int | None = None,
    *,
    now: datetime | None = None,
) -> EditChange:
    """Remove a box's edit, so it follows its sources again (``DELETE /{h}/blocks/{tag}/edit``): a version "Reset “<label>”
    to the filled-in text", always a version of its own (DA-12). A box with no edit is left as it is and nothing is written.
    404 ``no_decision`` when nothing is stored; 409 ``not_editable`` for a box that cannot be edited; the same refusals for
    an issued decision, a stale ``version`` (checked when one is sent) and a moved template as ``save_edit``."""
    moment = now or _now()
    row = decision_row(session, record.id, lock=True)
    if row is None:
        raise Refused(404, NO_DECISION, "This hearing has no stored decision yet.")
    if row.status == ISSUED:
        session.rollback()
        raise Refused(409, DECISION_ISSUED_CODE, "This decision is issued. Make a new version to change it.")
    if version is not None and version != row.revision:
        session.rollback()
        raise _changed(session, record, user, jurisdiction)
    stored = dict(row.edits or {})
    try:
        built = _build(session, record, user, jurisdiction, row)
    except Refused as refused:
        if refused.code != TEMPLATE_NOT_AVAILABLE or tag not in stored:
            raise
        # The pinned template cannot be used any more: a moved template is shown first; otherwise the edit can still be
        # removed (as set_status draft works without a template, BD-decision-5-6), without a rebuild.
        _refuse_if_pin_moved(session, record, user, jurisdiction, row, moment)
        return _reset_without_template(session, record, user, jurisdiction, row, tag, stored, moment)
    block = built.document.blocks.get(tag)
    if tag not in stored:
        if block is None or not block.editable:
            raise _not_editable()
        session.rollback()
        return EditChange(_with_state(session, built, row), written=False)
    _refuse_if_pin_moved(session, record, user, jurisdiction, row, moment)
    stored.pop(tag)
    label = block.label if block is not None else tag
    after = _build(session, record, user, jurisdiction, row, edits=stored)
    snapshot = {**_snapshot(after, stored, row.quotes or []), RESET_TO_SOURCE: [tag]}
    previous = _version_row(session, row.id, row.version)
    assert previous is not None
    reset = decision_changes.reset_line(label)
    lines = [
        LINE_RESET_TO_SOURCE.format(label=label) if line == reset else line
        for line in decision_changes.summary_lines(previous.snapshot, snapshot)
    ]
    if LINE_RESET_TO_SOURCE.format(label=label) not in lines:
        lines.insert(0, LINE_RESET_TO_SOURCE.format(label=label))
    values: dict[str, Any] = {"edits": stored, "gap_count": len(after.document.gaps)}
    if row.status == READY and after.hash != row.ready_hash:
        values.update(status=DRAFT, ready_hash=None)
    _write_version(
        session,
        record,
        user,
        jurisdiction,
        row,
        values=values,
        kind=KIND_RESET,
        lines=lines,
        snapshot=snapshot,
        content_hash_=after.hash,
        now=moment,
    )
    session.refresh(row)
    return EditChange(_with_state(session, after, row), written=True)


def _reset_without_template(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    row: HearingDecision,
    tag: str,
    stored: dict[str, Any],
    now: datetime,
) -> EditChange:
    """Remove a box's edit when the pinned template cannot be loaded, so nothing can be rebuilt: the version is the newest
    one's snapshot with that edit taken out of ``edits`` (what a restore reads), its hash is the newest one's, and the
    document answered is the one the snapshot holds (as the reopen's fallback). That version's block text for the box is the
    last one known, not the source's; the next write that can be built writes a true snapshot (BD-decision-6-11)."""
    previous = _version_row(session, row.id, row.version)
    assert previous is not None
    stored.pop(tag)
    snapshot = copy.deepcopy(previous.snapshot)
    snapshot["edits"] = copy.deepcopy(stored)
    snapshot[RESET_TO_SOURCE] = [tag]
    block = ((snapshot.get("document") or {}).get("blocks") or {}).get(tag) or {}
    label = block.get("label") or tag
    values: dict[str, Any] = {"edits": stored}
    if row.status == READY:
        values.update(status=DRAFT, ready_hash=None)
    _write_version(
        session,
        record,
        user,
        jurisdiction,
        row,
        values=values,
        kind=KIND_RESET,
        lines=[LINE_RESET_TO_SOURCE.format(label=label)],
        snapshot=snapshot,
        content_hash_=previous.content_hash,
        now=now,
    )
    session.refresh(row)
    fallback = DecisionDocument.model_validate(snapshot["document"]).model_copy(update={"layout": [], "state": DRAFT})
    return EditChange(_document_after_reopen(session, record, user, jurisdiction, row, fallback), written=True)


# --- quotes: add and remove (decision-8) ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class QuoteChange:
    """What ``add_quote`` or ``remove_quote`` did: the document as it now stands and whether anything was written (a repeat
    of a quote that is already there writes nothing)."""

    document: DecisionDocument
    written: bool


def clock_of(seconds: float) -> str:
    """A time in the recording as the Transcript page writes it: minutes (not limited to 59) and two-digit seconds."""
    whole = max(0, int(seconds))
    return f"{whole // 60}:{whole % 60:02d}"


def _passage(
    session: Session, record: hearings.HearingRecord, job_id: UUID, segment_id: str
) -> tuple[SpeechBatchJob, DialogueEntry]:
    """The passage a quote is of, found by the ids alone, read as the Transcript page reads it (a transcript saved before
    passages had ids gives each the id derived from its content, ``transcript_entries.entries_with_ids``). 404
    ``job_not_found`` for a recording that is not one of this hearing's days; 404 ``segment_not_found``; 422 ``not_speech``
    for an automated announcement."""
    job = next((day for day in hearings.days_of(session, record.id) if day.id == job_id), None)
    if job is None:
        raise Refused(404, JOB_NOT_FOUND, "This recording is not part of this hearing.")
    announcements = feature_flags.is_transcript_announcements_enabled()
    entries = transcript_entries.to_dialogue_entries(job, announcements=announcements) or []
    entry = next((e for e in entries if e.id and e.id == segment_id), None)
    if entry is None:
        raise Refused(404, SEGMENT_NOT_FOUND, "This passage is not in the recording.")
    if entry.kind == ANNOUNCEMENT:
        raise Refused(422, NOT_SPEECH, "An automated announcement cannot be quoted.")
    return job, entry


def _quote_of(job: SpeechBatchJob, entry: DialogueEntry, section_tag: str, now: datetime) -> dict[str, Any]:
    """The stored quote (DA-15): what the passage says **now** (``effective_text``, the corrected words) kept as a snapshot,
    the speaker as the job shows it, and whether the passage still has words to check by the rule the Transcript page uses."""
    confidence = entry.review_confidence()
    return {
        "id": str(uuid4()),
        "recording_id": str(job.id),
        "day": hearings.day_date(job).isoformat(),
        "segment_id": entry.id,
        "start_time": entry.start_time,
        "speaker": entry.speaker.strip() or UNKNOWN_SPEAKER,
        "text": entry.effective_text(),
        "section_tag": section_tag,
        "unconfirmed_words": confidence is not None and confidence < review_counts.low_confidence_threshold(),
        "added_at": _iso(now),
    }


def _lines_without_edit_of(lines: list[str], label: str) -> list[str]:
    """The comparison's lines without ``Edited “<label>”``: a quote taken out of a box's text changes the box's edit, and the
    line the event writes already says what happened."""
    edited = decision_changes.edited_line(label)
    return [line for line in lines if line != edited]


def _box_of(built: Built, quote_id: str) -> str | None:
    return next((tag for tag, ids in built.quoted.items() if quote_id in ids), None)


def add_quote(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    job_id: UUID,
    segment_id: str,
    *,
    now: datetime | None = None,
) -> QuoteChange:
    """Quote a passage in the decision (``POST /{h}/quotes``, DIAAT-545, DIAAT-562, DA-15): **ids only**, the server reads the
    passage itself.

    The recording must be one of this hearing's days (404 ``job_not_found``, as it is in a jurisdiction without
    ``hearing_recordings``, where the recording area is not there either) and the passage in it (404
    ``segment_not_found``); an automated announcement is 422 ``not_speech``. The template must have a dictated box to put it
    under (409 ``no_quote_target``; also for a hearing with no template): the box labelled ``Evidence`` (any case), else the
    first dictated box. An issued decision is 409 ``decision_issued``. A passage already quoted is left as it is and the
    document is answered again (nothing is written). With no stored decision the first quote starts it, as the first edit
    does (version 1, then the quote as version 2, DA-7).

    The quote keeps the passage's corrected words as a snapshot: a later correction does not change it. It is one more
    paragraph under the box's own (``decision_preview``), is a version of kind ``quote`` whose line says who, when and where
    (``Quoted <speaker> at <time> under “<label>”``), takes a ready decision back to draft, and writes no audit row (D40).
    If the hearing's template has moved since the decision was last written the move is shown first (409
    ``decision_changed`` with the document, BD-decision-5-11), as for an edit."""
    moment = now or _now()
    if not jurisdiction.settings.features.hearing_recordings:
        raise Refused(404, JOB_NOT_FOUND, "This recording is not part of this hearing.")
    job, entry = _passage(session, record, job_id, segment_id)
    row = decision_row(session, record.id, lock=True)
    if row is not None and row.status == ISSUED:
        session.rollback()
        raise Refused(409, DECISION_ISSUED_CODE, "This decision is issued. Make a new version to add quotes.")
    if row is None and record.template_id is None:
        raise _no_quote_target()
    if row is not None and any(
        q.get("recording_id") == str(job.id) and q.get("segment_id") == entry.id for q in row.quotes or []
    ):
        session.rollback()
        return QuoteChange(read_decision(session, record, user, jurisdiction), written=False)

    built = _build_or_follow_pin(session, record, user, jurisdiction, row, moment)
    target = decision_preview.quote_target(built.fields)
    if target is None:
        session.rollback()
        raise _no_quote_target()
    if row is not None:  # a write is certain now: a template that has moved is shown first
        _refuse_if_pin_moved(session, record, user, jurisdiction, row, moment)
    quote = _quote_of(job, entry, target.tag, moment)
    quotes = [*((row.quotes if row is not None else None) or []), quote]
    stored = dict(row.edits or {}) if row is not None else {}
    after = _build(session, record, user, jurisdiction, row, edits=stored, quotes=quotes)
    snapshot = _snapshot(after, stored, quotes)
    label = after.document.blocks[target.tag].label
    line = LINE_QUOTED.format(speaker=quote["speaker"], time=clock_of(entry.start_time), label=label)

    try:
        if row is None:
            document = _create_second_version(
                session,
                record,
                user,
                jurisdiction,
                built,
                after,
                snapshot,
                KIND_QUOTE,
                lambda first: [line, *decision_changes.summary_lines(first, snapshot)],
                moment,
                edits=stored,
                quotes=quotes,
            )
            return QuoteChange(document, written=True)
        previous = _version_row(session, row.id, row.version)
        assert previous is not None
        values: dict[str, Any] = {"quotes": quotes, "gap_count": len(after.document.gaps)}
        if row.status == READY and after.hash != row.ready_hash:
            values.update(status=DRAFT, ready_hash=None)
        _write_version(
            session,
            record,
            user,
            jurisdiction,
            row,
            values=values,
            kind=KIND_QUOTE,
            lines=[line, *decision_changes.summary_lines(previous.snapshot, snapshot)],
            snapshot=snapshot,
            content_hash_=after.hash,
            now=moment,
        )
    except Refused as refused:
        # Two requests for the same passage at once: the loser finds it there. No ``version`` was sent, so nothing was stale.
        found = refused.document is not None and any(
            q.recording_id == quote["recording_id"] and q.segment_id == entry.id for q in refused.document.quotes
        )
        if refused.code == DECISION_CHANGED and found:
            assert refused.document is not None
            return QuoteChange(refused.document, written=False)
        raise
    session.refresh(row)
    return QuoteChange(_with_state(session, after, row), written=True)


def remove_quote(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    quote_id: str,
    *,
    now: datetime | None = None,
) -> QuoteChange:
    """Take one quote out of the decision (``DELETE /{h}/quotes/{id}``, DIAAT-545): a version "Removed the quote at <time>",
    a ready decision back to draft. 404 ``quote_not_found`` for an id that is not one of this decision's quotes (also when
    nothing is stored); 409 ``decision_issued`` for an issued one; the moved-template rule as for an edit.

    A quote that the judge's edit of its box already holds (they saved the box with it in the text, ``quotes_inline``) is
    taken out of the text too: its paragraph is removed if it is still exactly as the quote printed it. A paragraph the
    judge has changed since is theirs and stays (BD-decision-8-3); the version history keeps both texts."""
    moment = now or _now()
    row = decision_row(session, record.id, lock=True)
    if row is not None and row.status == ISSUED:
        session.rollback()
        raise Refused(409, DECISION_ISSUED_CODE, "This decision is issued. Make a new version to remove quotes.")
    found = next((q for q in (row.quotes if row is not None else None) or [] if q.get("id") == quote_id), None)
    if row is None or found is None:
        session.rollback()
        raise Refused(404, QUOTE_NOT_FOUND, "This quote is not in the decision.")

    built = _build_or_follow_pin(session, record, user, jurisdiction, row, moment)
    _refuse_if_pin_moved(session, record, user, jurisdiction, row, moment)  # a write is certain now
    tag = _box_of(built, quote_id)
    quotes = [q for q in row.quotes or [] if q.get("id") != quote_id]
    stored = copy.deepcopy(row.edits or {})
    edit = stored.get(tag) if tag is not None else None
    if isinstance(edit, dict) and quote_id in (edit.get("quotes_inline") or []):
        printed = decision_preview.quote_text(Quote.model_validate(found))
        paragraphs = list(edit.get("paragraphs") or [])
        at = next((i for i, p in enumerate(paragraphs) if isinstance(p, dict) and p.get("text") == printed), None)
        if at is not None:
            del paragraphs[at]
            if not any(isinstance(p, dict) and str(p.get("text") or "").strip() for p in paragraphs):
                # The judge had deleted the box's own words: with the quote gone nothing is left of the edit, so the box
                # follows its sources again (as ``save_edit`` does when the words return to them) (BD-decision-8-8).
                stored.pop(tag)
                paragraphs = []
        inline = [i for i in edit["quotes_inline"] if i != quote_id]
        edit["paragraphs"] = paragraphs
        if inline:
            edit["quotes_inline"] = inline
        else:
            edit.pop("quotes_inline")

    after = _build(session, record, user, jurisdiction, row, edits=stored, quotes=quotes)
    snapshot = _snapshot(after, stored, quotes)
    previous = _version_row(session, row.id, row.version)
    assert previous is not None
    label = after.document.blocks[tag].label if tag in after.document.blocks else ""
    lines = [
        LINE_QUOTE_REMOVED.format(time=clock_of(found.get("start_time") or 0)),
        *_lines_without_edit_of(decision_changes.summary_lines(previous.snapshot, snapshot), label),
    ]
    values: dict[str, Any] = {"quotes": quotes, "edits": stored, "gap_count": len(after.document.gaps)}
    if row.status == READY and after.hash != row.ready_hash:
        values.update(status=DRAFT, ready_hash=None)
    _write_version(
        session,
        record,
        user,
        jurisdiction,
        row,
        values=values,
        kind=KIND_QUOTE,
        lines=lines,
        snapshot=snapshot,
        content_hash_=after.hash,
        now=moment,
    )
    session.refresh(row)
    return QuoteChange(_with_state(session, after, row), written=True)


def _no_quote_target() -> Refused:
    return Refused(409, NO_QUOTE_TARGET, "This template has no dictated section to put a quote under.")


# --- the versions: list, view, restore (decision-7) -----------------------------------------------------------------------


@dataclass(frozen=True)
class CreatedVersion:
    """``POST /{h}/versions``: the decision, the number of the version the judge now has kept, and whether this call
    kept it (false: nothing had changed since that version)."""

    document: DecisionDocument
    number: int
    created: bool


def create_version(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
) -> CreatedVersion:
    """The judge's "Create version" (agreed 2026-12-31): the decision as it now stands is kept as a version, and the next
    save starts a new one. Details and Notes are saved to the hearing, not to the decision, so the document is built now:
    the working version takes what they changed and is kept; with none (the newest is kept already), a version is added
    if the document differs from it. Nothing has changed (or the decision is issued, its version kept already): nothing
    is written and ``created`` is false. With nothing stored yet the decision is started, and that is version 1.

    The hearing's workspace is held still first, then the decision row (the order a restore and a hearing's delete take
    them), so neither a Details save nor a decision save lands between the build and the commit. The answer is made
    before the commit: a build that fails (the template is not available) keeps nothing. ``revision`` is not raised: what
    the page shows does not change, so a save the page has in flight is not refused."""
    had_workspace = hearings.lock_workspace(session, record.id, jurisdiction.id) is not None
    row = decision_row(session, record.id, lock=True)
    # The hearing's template pin as it is now, held still: the one the route read may be older, and this request has no
    # ``version`` to be refused on, so following that one could move the decision back to a template the hearing has left.
    # With no decision yet it is read but not held: the insert below comes first and the hearing row after it, as in every
    # first decision write, so a first edit made meanwhile never waits on this one while this waits on its insert.
    record = hearings.lock_template_pin(session, record, lock=row is not None)
    if row is None:
        # Started now, under the locks already held (a Details or Notes save waits for them): version 1, kept.
        built = _build(session, record, user, jurisdiction, None)
        if not had_workspace and hearings.workspace_exists(session, record.id):
            session.rollback()
            raise _changed(session, record, user, jurisdiction)
        started_at = _now()
        row, first = _started(built, record, user, jurisdiction, started_at)
        try:
            session.add(row)
            session.flush()  # the unique hearing_id is checked here
            session.add(first)
            _make_durable(session, record.id, started_at)
            # The hearing row is held now (after the insert, as every first decision write takes it), so the workspace
            # and the pin are checked again under it: a first Details or Notes save takes this row before it inserts the
            # workspace, so one that got in since the check above is seen here, and a later one waits for this commit.
            held = hearings.lock_template_pin(session, record)
            if (not had_workspace and hearings.workspace_exists(session, record.id)) or (
                held.template_id,
                held.template_revision,
            ) != (record.template_id, record.template_revision):
                session.rollback()
                raise _changed(session, record, user, jurisdiction)
            # The answer is made while the rows are still held: read after the commit, it could pair this text with the
            # token of a save another tab made since, and the page would then overwrite that save.
            document = _with_state(session, built, row)
            session.commit()
        except IntegrityError:
            session.rollback()
            if decision_row(session, record.id) is None:
                raise Refused(404, "hearing_not_found", "Hearing not found") from None
            # Another request started it meanwhile (a first save, say, into a working version): kept as any other.
            return create_version(session, record, user, jurisdiction)
        return CreatedVersion(document, 1, True)
    if row.status == ISSUED:
        number = row.version
        document = _issued_document(session, row)
        session.rollback()
        return CreatedVersion(document, number, False)
    now = _now()
    # As for an edit: a template that can no longer be used, or a hearing that has moved to another template since,
    # moves the pin first and is 409 ``decision_changed`` with the document under the new one, to read before keeping it.
    built = _build_or_follow_pin(session, record, user, jurisdiction, row, now)
    _refuse_if_pin_moved(session, record, user, jurisdiction, row, now)
    if not had_workspace and hearings.workspace_exists(session, record.id):
        # A first Details or Notes save was made while this built from a hearing with none: there was no row to hold
        # still. Nothing is kept; the judge asks again.
        session.rollback()
        raise _changed(session, record, user, jurisdiction)
    document = _with_state(session, built, row)
    snapshot = _snapshot(built, row.edits or {}, row.quotes or [])
    # The list reads the decision's gaps from the row: Details may have filled or cleared one since its last save. A
    # ready decision whose document is no longer the one marked ready goes back to draft, as on any other write (the page
    # reads it as draft already, so ``revision`` still need not be raised).
    values: dict[str, Any] = {"gap_count": len(built.document.gaps)}
    if row.status == READY and built.hash != row.ready_hash:
        values.update(status=DRAFT, ready_hash=None)
    session.execute(sa_update(HearingDecision).where(col(HearingDecision.id) == row.id).values(**values))
    working = _working(session, row)
    if working is not None:
        # What Details and Notes changed since its last save (the words, an answer, what was dictated under a box) is
        # written in before it is kept.
        if _what_it_holds(working.snapshot) != _what_it_holds(snapshot):
            lines = decision_changes.summary_lines(working.snapshot, snapshot)
            working.summary = _joined_lines(session, row, working, lines, snapshot)
            working.snapshot, working.content_hash = snapshot, built.hash
        working.kind, working.created_datetime = KIND_SAVED, now
        number = working.number
        session.add(working)
    else:
        newest = _version_row(session, row.id, row.version)
        # The same content: what the snapshots hold (answers, dictation and template included), not only the printed text.
        if newest is not None and _what_it_holds(newest.snapshot) == _what_it_holds(snapshot):
            number = row.version
            session.commit()  # only the gap count, made right
            return CreatedVersion(document, number, False)
        number = row.version + 1
        session.execute(sa_update(HearingDecision).where(col(HearingDecision.id) == row.id).values(version=number))
        session.add(
            HearingDecisionVersion(
                decision_id=row.id,
                number=number,
                created_datetime=now,
                user_id=user.id,
                kind=KIND_SAVED,
                summary=decision_changes.summary_lines(newest.snapshot if newest is not None else None, snapshot),
                locked=False,
                snapshot=snapshot,
                content_hash=built.hash,
            )
        )
    hearings.touch_activity(session, record.id, now)  # a version kept is activity in the hearing, as every write is
    try:
        session.commit()
    except IntegrityError:  # pragma: no cover - the row is locked, so no other write can take the number
        session.rollback()
        raise _changed(session, record, user, jurisdiction) from None
    return CreatedVersion(document, number, True)


@dataclass(frozen=True)
class VersionItem:
    """One line of the Versions list (DIAAT-543 AC 5.1.2): which version, when, by whom, what changed in plain words (the
    version's ``summary``: no judge text), whether it is the newest and whether it is locked (issued)."""

    number: int
    created_at: datetime
    who: str
    summary: list[str]
    current: bool
    locked: bool


@dataclass(frozen=True)
class VersionPage:
    """A page of the list, newest first; ``next_before`` is the number to pass as ``before`` for the next (older) page, or
    ``None`` when this is the last."""

    versions: list[VersionItem]
    next_before: int | None


def _who(author_id: UUID, user: AuthenticatedUser) -> str:
    """The author as the recording history names them (``GET /hearings/{id}/history``: the name, else the email). Only the
    owner writes a decision, so every version is the caller's; a version by anyone else (it cannot happen today) would be
    "Another user", never a name."""
    return (user.name or user.email) if author_id == user.id else ANOTHER_USER


def list_versions(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    *,
    before: int | None = None,
    limit: int = VERSIONS_PAGE_SIZE,
) -> VersionPage:
    """The decision's versions, newest first, at most 50 a page (``limit`` is clamped to 1..50): ``before`` is a version
    number and the page holds the ones numbered lower. One query, and only the five columns the list shows are read (never
    a snapshot). 404 ``no_decision`` when the hearing has no stored decision. Writes nothing."""
    row = decision_row(session, record.id)
    if row is None:
        raise Refused(404, NO_DECISION, "This hearing has no stored decision yet.")
    size = max(1, min(limit, VERSIONS_PAGE_SIZE))
    query = sa_select(
        HearingDecisionVersion.number,
        HearingDecisionVersion.created_datetime,
        HearingDecisionVersion.user_id,
        HearingDecisionVersion.summary,
        HearingDecisionVersion.locked,
    ).where(col(HearingDecisionVersion.decision_id) == row.id)
    if before is not None:
        query = query.where(col(HearingDecisionVersion.number) < before)
    found = session.execute(query.order_by(col(HearingDecisionVersion.number).desc()).limit(size + 1)).all()
    page = found[:size]
    versions = [
        VersionItem(
            number=number,
            created_at=_aware(created) or created,
            who=_who(author, user),
            summary=[str(line) for line in (summary or [])],
            current=number == row.version,
            locked=bool(locked),
        )
        for number, created, author, summary, locked in page
    ]
    return VersionPage(versions, versions[-1].number if len(found) > size and versions else None)


def _version_or_404(session: Session, row: HearingDecision, number: int) -> HearingDecisionVersion:
    found = _version_row(session, row.id, number) if 1 <= number <= MAX_VERSION_NUMBER else None
    if found is None:
        session.rollback()
        raise Refused(404, VERSION_NOT_FOUND, "This version does not exist.")
    return found


def version_document(
    session: Session, record: hearings.HearingRecord, number: int, *, with_layout: bool = True
) -> DecisionDocument:
    """A version as it was, read only (``GET /{h}/versions/{n}``): the document its snapshot holds with the layout of the
    template file it was pinned to, never the hearing's live answers, dictation or notes (so an older version shows the old
    text and the old answers). ``state`` is ``issued`` for a locked version, else ``draft``; ``view`` says which version
    and whether it is the newest; no box is ``editable``. ``version`` is the **current** concurrency token (what a restore
    names), not the viewed number. 404 ``no_decision`` or ``version_not_found``. Writes nothing."""
    row = decision_row(session, record.id)
    if row is None:
        raise Refused(404, NO_DECISION, "This hearing has no stored decision yet.")
    target = _version_or_404(session, row, number)
    document = _with_presence(session, record.id, _snapshot_document(session, target.snapshot, with_layout=with_layout))
    moment = _iso(target.created_datetime)
    return document.model_copy(
        update={
            "blocks": {tag: block.model_copy(update={"editable": False}) for tag, block in document.blocks.items()},
            "state": ISSUED if target.locked else DRAFT,
            "version": row.revision,
            "saved_at": moment,
            "issued_at": moment if target.locked else None,
            "has_issued_version": _has_issued_version(session, row),
            "view": DocumentView(version=number, current=number == row.version),
        }
    )


@dataclass(frozen=True)
class RestoreChange:
    """What ``restore_version`` did: the document as it now stands and the controlled detail of the audit row."""

    document: DecisionDocument
    audit_detail: dict[str, Any]
    # The Details answers the restore changed, tag to answer (``None``: cleared), for the page to show (never audited).
    answers: dict[str, Any] = field(default_factory=dict)


def _without_trailing(words: list[str], quoted: list[str]) -> list[str]:
    """``words`` without the quote paragraphs printed at their end: each of ``quoted`` (in the order printed) that the last
    paragraphs are, matched from the end, one paragraph each. A paragraph of the box's own with a quote's words stays."""
    end = len(words)
    for text in reversed(quoted):
        if end > 0 and words[end - 1] == text:
            end -= 1
    return words[:end]


def _quotes_printed_under(
    snapshot: dict[str, Any], blocks: dict[str, Any], tag: str, fallback: str | None
) -> list[str]:
    """The quote paragraphs a version printed under box ``tag``, in order (``decision_preview._placed`` as the version
    had it): the quotes for that box, and, under ``fallback`` only (the box a new quote went to in the version's
    template), those whose own box that template did not have as a dictated box. With no ``fallback`` known (the
    version's template cannot be read), those are taken off nowhere: a paragraph of the judge's own is never lost."""
    dictated = {t for t, b in blocks.items() if isinstance(b, dict) and b.get("kind") == "dictated"}
    texts: list[str] = []
    for raw in snapshot.get("quotes") or []:
        try:
            quote = Quote.model_validate(raw)
        except ValueError:
            continue
        own_box = quote.section_tag in dictated
        if (own_box and quote.section_tag == tag) or (not own_box and fallback is not None and tag == fallback):
            texts.append(decision_preview.quote_text(quote))
    return texts


def _fallback_box_of(
    session: Session,
    jurisdiction: ActiveJurisdiction,
    user: AuthenticatedUser,
    snapshot: dict[str, Any],
    blocks: dict[str, Any],
) -> str | None:
    """The box a new quote went to under the version's template (``decision_preview.quote_target``). When that template
    cannot be read, the version shows it: the one dictated box whose last paragraphs are the quotes that would print
    under it as the fallback (its own and the others, in order); of several, the Evidence one. None when that does not
    single one out: nothing is then taken off as a quote."""
    pin = snapshot.get("template") or {}
    try:
        template = _template_of(session, jurisdiction, user, UUID(str(pin.get("id"))), pin.get("revision"))
    except (Refused, ValueError, TypeError):
        template = None
    if template is not None:
        target = decision_preview.quote_target(template.fields)
        return target.tag if target is not None else None
    found = []
    for tag, block in blocks.items():
        if not isinstance(block, dict) or block.get("kind") != "dictated":
            continue
        printed = _quotes_printed_under(snapshot, blocks, tag, tag)
        paragraphs = [p.get("text", "") if isinstance(p, dict) else "" for p in block.get("paragraphs") or []]
        if printed and paragraphs[-len(printed) :] == printed:
            found.append(tag)
    if len(found) > 1:
        # More than one ends so: the one a new quote goes to first, as ``quote_target`` chooses (Evidence).
        found = [
            tag
            for tag in found
            if tag.strip().casefold() == decision_preview.QUOTE_SECTION_TAG
            or str((blocks.get(tag) or {}).get("label") or "").strip().casefold()
            in decision_preview.QUOTE_SECTION_LABELS
        ]
    return found[0] if len(found) == 1 else None


def _edit_words(edit: Any) -> list[str] | None:
    paragraphs = edit.get("paragraphs") if isinstance(edit, dict) else None
    if not isinstance(paragraphs, list):
        return None
    return [p.get("text", "") for p in paragraphs if isinstance(p, dict)]


def _quote_line(before: list[Any], after: list[Any]) -> list[str]:
    """One line when a restore changed which passages are quoted: how many are put back, or that none are left."""

    def ids(quotes: list[Any]) -> list[Any]:
        return [q.get("id") if isinstance(q, dict) else None for q in quotes]

    if ids(before) == ids(after):
        return []
    if not after:
        return [LINE_QUOTES_REMOVED]
    return [f"Put back {len(after)} quote" + ("" if len(after) == 1 else "s")]


def restore_version(
    session: Session,
    record: hearings.HearingRecord,
    user: AuthenticatedUser,
    jurisdiction: ActiveJurisdiction,
    number: int,
    version: int | None,
    *,
    now: datetime | None = None,
) -> RestoreChange:
    """Put a version's text and answers back (``POST /{h}/versions/{n}/restore``, DIAAT-543 AC 5.1.3, DA-12): "This makes
    a new version with version {n}'s text and answers."

    * **Answers.** Each question box the version had is answered in Details as it was then (an answer it did not have is
      cleared), in the same transaction (``hearings.put_answers``): the hearing's workspace changes as a save of Details
      would, so a tab that read it before is refused and puts its own changes on top. A question the template has asked
      since the version was made is left as it is. ``RestoreChange.answers`` is what changed, for the page to show.
    * **Text.** The version's edits and quotes are put back, then every box the version had that still prints other words
      than it did is given the version's words as the judge's edit (as if typed: ``_edit_for``), so the decision reads as
      the version did. The notes and the dictation are not written: a dictated box shows the version's words as an edit.
      A box the version had as a gap (nothing to print) is left as it is now.
    * The hearing's current template pin is kept: a restore never moves the decision back to the template the old version
      was made under. A box not in the current template, or no longer one a judge can edit, is not restored, and the
      version's lines say which (``Not restored: “<label>” ...``).

    ``version`` is the current ``revision`` the caller read (the concurrency token): a stale or missing one is 409
    ``decision_changed`` with the current document, and nothing is written. An issued decision is refused (409
    ``decision_issued``: make a new version first); an unknown version is 404 ``version_not_found``; no stored decision is
    404 ``no_decision``. The restore is always a new version of kind ``restored``, never joined to another, with the lines
    ``Restored version <n>``, what changed and what was not restored. A ready decision whose content now differs goes back
    to draft. If the hearing's template has moved since the decision was last written, the pin moves first and the answer
    is 409 ``decision_changed`` with the document under the new template (BD-decision-5-11)."""
    moment = now or _now()
    # The workspace is held still before it is read, and before the decision row, the order deleting a hearing takes them
    # in: the answers compared below are the ones the restore writes over, and a Details save waits until the restore has
    # committed (then it is refused and puts its own changes on top).
    had_workspace = hearings.lock_workspace(session, record.id, jurisdiction.id) is not None
    row = decision_row(session, record.id, lock=True)
    if row is None:
        raise Refused(404, NO_DECISION, "This hearing has no stored decision yet.")
    # The hearing's template pin as it is now, held still until the commit (as ``create_version``): the restore checks its
    # answers against that template, and a hearing moved since the route read it is followed (409), never missed. A first
    # Details save takes this row before it inserts the workspace, so none lands after the check for one below either.
    record = hearings.lock_template_pin(session, record)
    if row.status == ISSUED:
        session.rollback()
        raise Refused(409, DECISION_ISSUED_CODE, "This decision is issued. Make a new version to change it.")
    target = _version_or_404(session, row, number)
    if version is None or version != row.revision:
        session.rollback()
        raise _changed(session, record, user, jurisdiction)

    current = _build_or_follow_pin(session, record, user, jurisdiction, row, moment)
    _refuse_if_pin_moved(session, record, user, jurisdiction, row, moment)  # a write is certain now
    base_version = _version_row(session, row.id, row.version)
    assert base_version is not None

    snapshot_before = target.snapshot or {}
    # Read as stored, not validated: a version written by an earlier release keeps whatever its document had then.
    old_blocks: dict[str, dict[str, Any]] = {
        tag: block
        for tag, block in ((snapshot_before.get("document") or {}).get("blocks") or {}).items()
        if isinstance(block, dict)
    }

    # The answers: every question box the version had, as it was then.
    old_answers = snapshot_before.get("answers") or {}
    questions = {tag for tag, block in current.document.blocks.items() if block.kind == "question"}
    answers = {
        tag: copy.deepcopy(old_answers.get(tag))
        for tag in sorted(questions)
        if (old_blocks.get(tag) or {}).get("kind") == "question"
        and old_answers.get(tag) != current.inputs.values.get(tag)
    }
    left_out: list[str] = []
    # A question the version had that this template no longer asks: its answer is not put back.
    for tag, old in old_blocks.items():
        if old.get("kind") == "question" and tag not in current.document.blocks:
            left_out.append(LINE_NOT_IN_TEMPLATE.format(label=old.get("label") or tag))
    # An answer the question no longer takes (a list item deleted since, an option removed) is not put back.
    _kept, _missing, problems = check_values_detailed(
        current.fields, {tag: value for tag, value in answers.items() if value is not None}, current.lists
    )
    for problem in problems:
        if problem.kind == "invalid" and problem.tag in answers:
            answers.pop(problem.tag)
            left_out.append(LINE_NOT_AN_ANSWER.format(label=current.document.blocks[problem.tag].label))
    workspace_revision: int | None = None
    if answers:
        try:
            workspace_revision = hearings.put_answers(
                session, record, user.id, jurisdiction.id, answers, now=moment, had_workspace=had_workspace
            )
        except hearings.WorkspaceRaced:
            session.rollback()
            raise _changed(session, record, user, jurisdiction) from None

    kept: dict[str, Any] = {}
    for tag, edit in (snapshot_before.get("edits") or {}).items():
        block = current.document.blocks.get(tag)
        if block is None:
            left_out.append(LINE_NOT_IN_TEMPLATE.format(label=(old_blocks.get(tag) or {}).get("label") or tag))
        elif not block.editable:
            left_out.append(LINE_NOT_EDITABLE.format(label=block.label))
        elif _edit_words(edit) is not None:
            kept[tag] = copy.deepcopy(edit)
    quotes = copy.deepcopy(snapshot_before.get("quotes") or [])
    snapshot_edits = set(kept)

    # The text: every box the version had that prints other words now is given the version's words.
    made = _build(session, record, user, jurisdiction, row, edits=kept, quotes=quotes)
    fallback = _fallback_box_of(session, jurisdiction, user, snapshot_before, old_blocks) if quotes else None
    for tag, old in old_blocks.items():
        block = made.document.blocks.get(tag)
        paragraphs = old.get("paragraphs")
        if block is None or not block.editable:
            # A box the judge could edit then that this template no longer has, or no longer lets them edit.
            if old.get("editable") is True:
                line = (
                    LINE_NOT_IN_TEMPLATE.format(label=old.get("label") or tag)
                    if block is None
                    else LINE_NOT_EDITABLE.format(label=block.label)
                )
                if line not in left_out:
                    left_out.append(line)
            continue
        if old.get("state") is None or not isinstance(paragraphs, list):
            continue
        if old.get("state") in ("gap", "empty_dictated"):
            # The version printed nothing of its own here (a placeholder, and any quotes under it, which come back as
            # quotes). The box's own words go back to none: an edit with no words, which leaves the box empty and its
            # gap in place (the decision stays incomplete, as it was), never the quotes taken as words.
            current = _current_paragraphs(block)
            own = current[: len(current) - len(made.extras.get(tag, []))]
            if block.state in ("gap", "empty_dictated") or not any(p.text.strip() for p in own):
                continue
            kept[tag] = {
                "paragraphs": [],
                "edited_at": _iso(moment),
                # As a save makes it (``_edit_for``): the words the box's sources give, or its own words now.
                "base_hash": derived_hash(
                    [p.text for p in made.derived[tag]] if tag in made.derived else [p.text for p in own]
                ),
            }
            continue
        words = [p.get("text", "") if isinstance(p, dict) else "" for p in paragraphs]
        if words == [p.text for p in _current_paragraphs(block)]:
            continue
        if tag in snapshot_edits:
            # The version's own edit of this box is back already (with any quotes reworded in it): it prints what the
            # version printed; a quote moved under it since prints under it, as a quote.
            continue
        # The quotes the version printed under this box stay quotes: they were printed after its own words, so only
        # those last paragraphs are taken off. Which ones is the version's placement, not today's (a template change
        # may have moved a quote since): its own box's, and any whose box the version's template did not have.
        own_words = _without_trailing(words, _quotes_printed_under(snapshot_before, old_blocks, tag, fallback))
        if fallback is None:
            # The version's fallback box is not known. A box that printed its sources' words and then quotes that would
            # have printed under it as the fallback held those quotes, not words of the judge's: taken off only when
            # what is left is the box's sources' words, so nothing of the judge's is lost; ``_edit_for`` then makes no
            # edit, and the box goes on following dictation.
            as_fallback = _without_trailing(words, _quotes_printed_under(snapshot_before, old_blocks, tag, tag))
            if _edit_for(made, tag, as_fallback, None, moment, inline=False) is None:
                own_words = as_fallback
        # Made from the dictation as it is now (no warning until it changes): the box's edit before the restore, which
        # this replaces, is not where these words came from, so its ``base_hash`` is not kept.
        edit = _edit_for(made, tag, own_words, None, moment, inline=False)
        if edit is None:
            kept.pop(tag, None)
        else:
            kept[tag] = edit

    after = _build(session, record, user, jurisdiction, row, edits=kept, quotes=quotes)
    snapshot = _snapshot(after, kept, quotes)
    if not answers and not had_workspace and hearings.workspace_exists(session, record.id):
        # A first Details save was made while the restore read a hearing with none (checked after the last read, so
        # any it saw is caught): the version would record its answers as the restored ones. Nothing is written; the
        # judge reads the decision as it now is.
        session.rollback()
        raise _changed(session, record, user, jurisdiction)
    lines = [
        LINE_RESTORED.format(number=number),
        *decision_changes.summary_lines(base_version.snapshot, snapshot),
        *_quote_line(row.quotes or [], quotes),
        *sorted(left_out),
    ]
    values: dict[str, Any] = {"edits": kept, "quotes": quotes, "gap_count": len(after.document.gaps)}
    if row.status == READY and after.hash != row.ready_hash:
        values.update(status=DRAFT, ready_hash=None)
    elif row.status == READY:
        # Still ready: the restore checked the whole decision against Details as they now are (held still since it
        # began), so the list compares against this revision (DIAAT-542), the one it saved if it saved one.
        # With no workspace when it began, the mark is "none" (a first save made since is newer, so the list reads
        # it as drafting), never a revision read after the check above.
        values["ready_workspace_revision"] = (
            workspace_revision
            if workspace_revision is not None
            else (_workspace_revision(session, record.id) if had_workspace else NO_WORKSPACE)
        )
        values["ready_workspace_mark"] = row.revision + 1  # the revision this write leaves
    _write_version(
        session,
        record,
        user,
        jurisdiction,
        row,
        values=values,
        kind=KIND_RESTORED,
        lines=lines,
        snapshot=snapshot,
        content_hash_=after.hash,
        now=moment,
        new_version=True,
    )
    session.refresh(row)
    return RestoreChange(
        _with_state(session, after, row),
        {"from_version": number, "to_version": row.version},
        answers=answers,
    )


def audit_restore(user: AuthenticatedUser, hearing_id: UUID, change: RestoreChange) -> None:
    """The audit row of a restore (``decision.restore``, D40) on the hearing, with ``from_version`` and ``to_version`` and
    nothing else. Fail-open, as ``audit_status`` is."""
    record_audit(
        DECISION_RESTORED,
        actor_id=user.id,
        outcome=SUCCESS,
        object_type="hearing",
        object_id=hearing_id,
        detail=change.audit_detail,
    )

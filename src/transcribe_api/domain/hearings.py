"""Hearings with several recording days (DIAAT-428).

A hearing (the ``hearing`` table) is what a Judge sees as one recording: its days are the jobs
(``transcription_job``) whose ``hearing_id`` names it, each a recording of its own with its own
transcript, ordered by ``hearing_date``, then by when the recording started (DIAAT-459: as its file name
says, else when it was uploaded), then by the index of the file within the recording, then upload time, then
id. Every new job is a day of a hearing: of a new one whose id is the job's, or of one of its owner's that it
is added to.

Rolling deploys: ``hearing_id`` and ``hearing_date`` are nullable until a later migration makes them
required, so a job written by the previous release has neither. Such a job is a one-day hearing whose id
is the job's, dated the day it was uploaded in London unless its judge has given it a date since
(``hearing_of``, ``day_date``, ``find_hearing``): the hearing 0019 would have made of it.

DIAAT-554 (0028): a hearing also has a normalised ``reference_key`` (``normalise_reference``, D5: match
suggestions within one user and jurisdiction), its own date, the template it started with, ``durable`` and
``last_activity_at``. ``new_hearing`` and ``name_hearing`` keep the key right; the explicit command
``python -m transcribe_api.domain.hearings backfill-reference-keys`` fills it for hearings that predate it.

DIAAT-554 (part b): a hearing can be made before it has a recording (``create_hearing``, idempotent), pinned to
the template version a judge started it with (``resolve_pin``, ``hearing_template_state``) and edited
(``edit_hearing``). ``own_hearing`` and ``hearing_access`` are the one own-record check of the recording and the
hearing-record routers (each writes its own refusal), and ``validate_case_reference`` the one set of rules for a
case reference a judge types.

DIAAT-554 (part c, 0031): a dictation (``Transcription``) is linked to a hearing only by its judge
(``link_dictation``, ``unlink_dictation``; D2: never automatic), or at submission with a ``hearing_id`` the
judge sent (``settle_new_dictation``). A hearing may have several dictations (BD-G); ``dictation_ids_of`` lists
them, newest first. ``reference_key_of_title`` is the heuristic that gives an old dictation its key.

DIAAT-554 (part d, 0032, D30): a hearing's workspace (``HearingWorkspace``) is the durable copy of the live draft: the
dictated transcript, the notes and the answers, one row per hearing, saved by ``save_workspace`` (last write wins, or
compare-and-set against ``base_revision``), counted by ``workspace_counts`` (the numbers the hearing list reads instead
of the bodies), read by ``get_workspace`` and cleared by ``delete_workspace``.

DIAAT-554 (part e, D5): ``find_matches`` suggests the caller's own hearings in the active jurisdiction whose normalised
case reference equals the one typed. Read-only; a judge chooses, nothing is ever merged.

DIAAT-554 (part f, D4, BD-F): ``delete_hearing_records`` deletes a hearing and what belongs to it once every day is gone:
its workspace goes, its dictations are unlinked and kept, then the hearing row. ``delete_hearing_if_empty`` is the
other path (the last day of a recording): it never deletes a durable hearing, or one holding notes or a dictation,
unless ``force``.
"""

from __future__ import annotations

import argparse
import copy
import html
import json
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import and_, bindparam, distinct, func, or_
from sqlalchemy import delete as sa_delete
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from transcribe_api import jurisdiction_templates, setting_history
from transcribe_api.documents import content_loader
from transcribe_api.domain.interface_recording import without_transcripts
from transcribe_api.domain.models_dictation import SettingVersion, Transcription
from transcribe_api.domain.models_recording import (
    Hearing,
    HearingDecision,
    HearingDecisionVersion,
    HearingWorkspace,
    JobStatus,
    SpeechBatchJob,
)
from transcribe_api.domain.recording_names import RecordingName, read_recording_name, shown_case_reference
from transcribe_api.runtime.security_events import (
    JOB,
    TRANSCRIPTION,
    record_jurisdiction_blocked,
    record_ownership_violation,
)

LONDON = ZoneInfo("Europe/London")

DayState = Literal["processing", "complete", "failed"]
HearingStatus = Literal["processing", "completed", "failed", "partial"]

# What a hearing keeps of its first recording's metadata; the rest (the file name) is each day's own.
HEARING_METADATA_KEYS = ("case_reference", "tribunal")

REFERENCE_KEY_LENGTH = 200
CASE_REFERENCE_MAX_LENGTH = 200
# Control and format characters, line and paragraph separators, lone surrogates: none belongs in a one-line name.
_NOT_IN_A_CASE_REFERENCE = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
# The column ``hearing.create_key`` is 64 characters.
CREATE_KEY_MAX_LENGTH = 64
# The code of the 404 every hearing-record route, and a submission that names a hearing, answers while the flag
# ``hearing_records`` is not in effect.
HEARING_RECORDS_OFF = "hearing_records_off"
# An autosave must not rewrite the hearing row on every save (touch_activity).
ACTIVITY_INTERVAL = timedelta(seconds=30)
BACKFILL_BATCH = 500


def _now() -> datetime:
    return datetime.now(UTC)


def validate_case_reference(value: str) -> str:
    """The case reference a judge typed, trimmed: 1 to 200 characters, one line of text, with no control or format
    character. Raises ``ValueError`` with the message the recording router's ``CaseReferenceRequest`` has always
    given (it and the hearing-record routes both call this, so a reference is judged one way)."""
    value = value.strip()
    if not value:
        raise ValueError("case_reference must not be empty")
    if len(value) > CASE_REFERENCE_MAX_LENGTH:
        raise ValueError(f"case_reference must be at most {CASE_REFERENCE_MAX_LENGTH} characters")
    if any(unicodedata.category(c) in _NOT_IN_A_CASE_REFERENCE for c in value):
        raise ValueError("case_reference must be one line of text")
    return value


def normalise_reference(value: object) -> str | None:
    """The key match suggestions compare (D5): NFKC, case-folded, only letters and digits kept, at most 200
    characters. ``PA/01234/2026``, ``pa 01234 2026`` and ``PA_01234_2026`` all give ``pa012342026``. It never
    strips letters or transliterates, and ``A/12`` and ``A12`` are equal (D5: ignore spacing and punctuation;
    a suggestion for the judge to confirm, never an automatic link). ``None`` if ``value`` is not a string or
    nothing is left."""
    if not isinstance(value, str):
        return None
    folded = unicodedata.normalize("NFKC", value).casefold()
    key = "".join(character for character in folded if character.isalnum())
    return key[:REFERENCE_KEY_LENGTH] or None


def reference_key_of(stored: object, file_names: list[object]) -> str | None:
    """The key of the case reference a judge *sees*: an old automatic reference made from a recorder's file name
    shows as the case number in the name (DIAAT-459), so that is what is normalised."""
    return normalise_reference(shown_case_reference(stored, file_names))


def reference_key_of_title(title: object) -> str | None:
    """The key of an old dictation, from its title (``"{template name}: {first text answer}"``, the document
    plan's title): the text after the first ``": "``, normalised. A title with no ``": "`` (a dictation made
    with no text answer is titled with the template's name alone), or with nothing left after it, has no key.
    A heuristic that can only mis-suggest (a template whose name itself contains ``": "`` gives the rest of
    its name): a key is a suggestion for the judge to confirm, never a link (D2)."""
    if not isinstance(title, str) or ": " not in title:
        return None
    return normalise_reference(title.split(": ", 1)[1])


def london_date(moment: datetime) -> date:
    if moment.tzinfo is None:  # SQLite returns naive values; they are UTC
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(LONDON).date()


def today_in_london() -> date:
    return london_date(_now())


def hearing_of(job: SpeechBatchJob) -> UUID:
    return job.hearing_id or job.id


def day_date(job: SpeechBatchJob) -> date:
    return job.hearing_date or london_date(job.created_datetime)


def _created_utc(job: SpeechBatchJob) -> datetime:
    created = job.created_datetime
    return created.replace(tzinfo=UTC) if created.tzinfo is None else created


def recording_name(job: SpeechBatchJob) -> RecordingName | None:
    return read_recording_name((job.metadata_ or {}).get("audio_file_name"))


def date_named_in(metadata: dict | None) -> date | None:
    named = read_recording_name((metadata or {}).get("audio_file_name"))
    return london_date(named.started_at) if named else None


def hearing_case_reference(stored: object, days: list[SpeechBatchJob]) -> object:
    return shown_case_reference(stored, [(day.metadata_ or {}).get("audio_file_name") for day in days])


def job_metadata_shown(metadata: dict | None) -> dict | None:
    stored = (metadata or {}).get("case_reference")
    if not isinstance(stored, str):
        return metadata
    shown = shown_case_reference(stored, [metadata.get("audio_file_name")])
    return metadata if shown == stored else {**metadata, "case_reference": shown}


def _order_key(job: SpeechBatchJob) -> tuple:
    named = recording_name(job)
    started = named.started_at if named else _created_utc(job)
    return (day_date(job), started, named.file_index if named else 0, _created_utc(job), str(job.id))


def order_days(days: list[SpeechBatchJob]) -> list[SpeechBatchJob]:
    return sorted(days, key=_order_key)


@dataclass(frozen=True)
class DayPlace:
    hearing_day_number: int
    recording_number: int
    recordings_on_day: int


def places_of(days: list[SpeechBatchJob]) -> list[DayPlace]:
    """``days`` must already be in order (``order_days``)."""
    per_date = Counter(day_date(day) for day in days)
    places: list[DayPlace] = []
    date_number = recording_number = 0
    previous: date | None = None
    for day in days:
        on = day_date(day)
        if on != previous:
            date_number, recording_number, previous = date_number + 1, 0, on
        recording_number += 1
        places.append(DayPlace(date_number, recording_number, per_date[on]))
    return places


def day_state(job: SpeechBatchJob) -> DayState:
    if job.status == JobStatus.SUCCEEDED:
        return "complete"
    if job.status == JobStatus.FAILED:
        return "failed"
    return "processing"


def hearing_status(days: list[SpeechBatchJob]) -> HearingStatus:
    states = [day_state(day) for day in days]
    if "processing" in states:
        return "processing"
    if all(state == "complete" for state in states):
        return "completed"
    if all(state == "failed" for state in states):
        return "failed"
    return "partial"


def hearing_metadata(metadata: dict | None) -> dict:
    return {key: metadata[key] for key in HEARING_METADATA_KEYS if (metadata or {}).get(key) is not None}


@dataclass(frozen=True)
class HearingRecord:
    """A hearing as the routes see it. ``stored`` is False for a job from before hearings."""

    id: UUID
    user_id: UUID | None
    jurisdiction_id: UUID | None
    metadata: dict = field(default_factory=dict)
    created_datetime: datetime | None = None
    updated_datetime: datetime | None = None
    stored: bool = True
    # DIAAT-554 (0028). A job from before hearings has none of them (and is not durable).
    reference_key: str | None = None
    hearing_date: date | None = None
    template_id: UUID | None = None
    template_revision: str | None = None
    durable: bool = False
    create_key: str | None = None
    last_activity_at: datetime | None = None


def _record(hearing: Hearing) -> HearingRecord:
    return HearingRecord(
        hearing.id,
        hearing.user_id,
        hearing.jurisdiction_id,
        hearing.metadata_ or {},
        hearing.created_datetime,
        hearing.updated_datetime,
        reference_key=hearing.reference_key,
        hearing_date=hearing.hearing_date,
        template_id=hearing.template_id,
        template_revision=hearing.template_revision,
        durable=bool(hearing.durable),
        create_key=hearing.create_key,
        last_activity_at=hearing.last_activity_at,
    )


def _unstored(job: SpeechBatchJob) -> HearingRecord:
    return HearingRecord(
        job.id,
        job.user_id,
        job.jurisdiction_id,
        hearing_metadata(job.metadata_),
        job.created_datetime,
        job.updated_datetime,
        stored=False,
    )


def find_hearing(session: Session, hearing_id: UUID, *, lock: bool = False) -> HearingRecord | None:
    """The hearing, or the job from before hearings with this id. ``lock`` holds the hearing's row
    against deletion until the transaction ends (a day being added to it)."""
    query = select(Hearing).where(Hearing.id == hearing_id)
    if lock:
        query = query.with_for_update(read=True, key_share=True)
    hearing = session.exec(query).first()
    if hearing is not None:
        return _record(hearing)
    job = session.exec(
        select(SpeechBatchJob)
        .options(*without_transcripts())
        .where(SpeechBatchJob.id == hearing_id, col(SpeechBatchJob.hearing_id).is_(None))
    ).first()
    return _unstored(job) if job is not None else None


HearingAccess = Literal["ok", "missing", "legacy_job", "not_owner", "other_jurisdiction"]


def hearing_access(record: HearingRecord | None, user_id: UUID, jurisdiction_id: UUID) -> HearingAccess:
    """Whether the hearing is the caller's and in the jurisdiction they work in (R3, DIAAT-389, DIAAT-334): ``ok``
    or why not. ``missing``, ``legacy_job`` (a job from before owners, which only an administrator may reach),
    ``not_owner`` and ``other_jurisdiction`` are all the same 404 to the caller; each router writes the refusal
    its own way (the recording area's audit writer, the dictation area's)."""
    if record is None:
        return "missing"
    if record.user_id is None:
        return "legacy_job"
    if record.user_id != user_id:
        return "not_owner"
    if record.jurisdiction_id != jurisdiction_id:
        return "other_jurisdiction"
    return "ok"


def own_hearing(session: Session, hearing_id: UUID, user_id: UUID, jurisdiction_id: UUID) -> HearingRecord | None:
    """The caller's own hearing in this jurisdiction (``find_hearing``, so a job from before hearings too), or None:
    unknown, another judge's, or another jurisdiction's, which the caller cannot tell apart. Nothing is written."""
    record = find_hearing(session, hearing_id)
    return record if hearing_access(record, user_id, jurisdiction_id) == "ok" else None


class IdempotencyKeyUsed(Exception):
    """The ``create_key`` was already used by this user in another jurisdiction."""


def hearing_for_create_key(
    session: Session, user_id: UUID, jurisdiction_id: UUID, create_key: str
) -> HearingRecord | None:
    """The hearing this user already made with ``create_key``, if any; ``IdempotencyKeyUsed`` if it is in another
    jurisdiction (the key is the user's, not a jurisdiction's, as a job's is, DIAAT-334)."""
    existing = _by_create_key(session, user_id, create_key)
    if existing is not None and existing.jurisdiction_id != jurisdiction_id:
        raise IdempotencyKeyUsed
    return existing


def _by_create_key(session: Session, user_id: UUID, create_key: str) -> HearingRecord | None:
    hearing = session.exec(
        select(Hearing).where(col(Hearing.user_id) == user_id, col(Hearing.create_key) == create_key)
    ).first()
    return _record(hearing) if hearing is not None else None


def create_hearing(
    session: Session,
    *,
    user_id: UUID,
    jurisdiction_id: UUID,
    case_reference: str,
    hearing_date: date | None = None,
    template_id: UUID | None = None,
    template_revision: str | None = None,
    create_key: str | None = None,
) -> tuple[HearingRecord, bool]:
    """Make a hearing before it has a recording or a dictation (New hearing), durable, and commit. ``case_reference``
    is already validated. With a ``create_key`` the call is idempotent: the same user with the same key gets the
    hearing already made back (``created`` False), whatever else is sent; the key used in another jurisdiction
    raises ``IdempotencyKeyUsed`` (DIAAT-460). Two requests with the same key together make one hearing."""
    if create_key is not None:
        existing = hearing_for_create_key(session, user_id, jurisdiction_id, create_key)
        if existing is not None:
            return existing, False
    now = _now()
    hearing = Hearing(
        id=uuid4(),
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_={"case_reference": case_reference},
        reference_key=normalise_reference(case_reference),
        hearing_date=hearing_date,
        template_id=template_id,
        template_revision=template_revision,
        durable=True,
        create_key=create_key,
        last_activity_at=now,
    )
    session.add(hearing)
    try:
        session.commit()
    except IntegrityError:
        # The one unique key is (user, create_key): the other request made it first.
        session.rollback()
        if create_key is None:
            raise
        existing = hearing_for_create_key(session, user_id, jurisdiction_id, create_key)
        if existing is None:
            raise
        return existing, False
    session.refresh(hearing)
    return _record(hearing), True


def new_hearing(session: Session, *, hearing_id: UUID, user_id: UUID, jurisdiction_id: UUID, metadata: dict) -> Hearing:
    """Add a hearing to the session, to be committed with its first day. Its reference key is of the reference
    as shown (the file name in ``metadata`` is the first day's, which may be where an automatic one came from)."""
    kept = hearing_metadata(metadata)
    hearing = Hearing(
        id=hearing_id,
        user_id=user_id,
        jurisdiction_id=jurisdiction_id,
        metadata_=kept,
        reference_key=reference_key_of(kept.get("case_reference"), [(metadata or {}).get("audio_file_name")]),
        last_activity_at=_now(),
    )
    session.add(hearing)
    return hearing


def store_unstored_hearing(session: Session, record: HearingRecord) -> None:
    """Make the job from before hearings a stored one-day hearing (a day is being added to it, or it is being
    renamed), as 0019 would have but keeping a date its judge has given it since, and commit at once: no lock
    on the job is held while the new day is prepared. Two requests doing it together store it once."""
    created = record.created_datetime or _now()
    session.execute(
        _insert_for(session)(Hearing.__table__)
        .values(
            id=record.id,
            created_datetime=created,
            user_id=record.user_id,
            jurisdiction_id=record.jurisdiction_id,
            metadata=record.metadata,
            last_activity_at=record.updated_datetime or created,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    session.execute(
        sa_update(SpeechBatchJob)
        .where(col(SpeechBatchJob.id) == record.id, col(SpeechBatchJob.hearing_id).is_(None))
        .values(
            hearing_id=record.id,
            hearing_date=func.coalesce(col(SpeechBatchJob.hearing_date), london_date(created)),
        )
    )
    session.commit()


def _locked_for_edit(session: Session, record: HearingRecord) -> Hearing | None:
    """The hearing row, locked for a change (a job from before hearings is stored first, but only while the job
    is held against deletion: see ``name_hearing``). None if the hearing is gone."""
    if not record.stored:
        job_held = session.exec(
            select(SpeechBatchJob.id)
            .where(col(SpeechBatchJob.id) == record.id)
            .with_for_update(read=True, key_share=True)
        ).first()
        if job_held is not None:
            store_unstored_hearing(session, record)
    return session.exec(
        select(Hearing)
        .where(col(Hearing.id) == record.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).first()


def name_hearing(session: Session, record: HearingRecord, case_reference: str) -> bool:
    """Give the hearing the case reference its judge typed (DIAAT-459), and commit. A job from before hearings
    is stored as a hearing first, as when a day is added to it, but only while the job is held against
    deletion: stored after the job was deleted, the hearing would have no day, so no list would show it and
    nothing would delete it. False if the hearing is gone. The hearing row's lock leaves its key alone, so it
    does not wait for a day being added, which holds the key (find_hearing)."""
    hearing = _locked_for_edit(session, record)
    if hearing is None:
        return False
    hearing.metadata_ = {**(hearing.metadata_ or {}), "case_reference": case_reference}
    hearing.reference_key = reference_key_of(
        case_reference,
        [(day.metadata_ or {}).get("audio_file_name") for day in days_of(session, record.id, transcripts=False)],
    )
    hearing.updated_datetime = hearing.last_activity_at = _now()
    session.add(hearing)
    session.commit()
    return True


_UNCHANGED: Any = object()


def edit_hearing(
    session: Session,
    record: HearingRecord,
    *,
    hearing_date: Any = _UNCHANGED,
    template_id: Any = _UNCHANGED,
    template_revision: Any = _UNCHANGED,
) -> list[str] | None:
    """Change the hearing's own date and the template it is pinned to, in one transaction, and commit. A
    value left out (``_UNCHANGED``) is not touched; ``None`` clears a date or the pin (a pin is a template and a
    revision, so clearing one clears both). The kinds that really changed, ``hearing_date`` and ``template``,
    in that order: setting what is already there changes nothing and is not reported. Nothing else is touched:
    the answers of a hearing are not a column of it (S-4.3: changing the template deletes no answer). None if
    the hearing is gone. A job from before hearings is stored first, as ``name_hearing`` does."""
    hearing = _locked_for_edit(session, record)
    if hearing is None:
        return None
    changed: list[str] = []
    if hearing_date is not _UNCHANGED and hearing_date != hearing.hearing_date:
        hearing.hearing_date = hearing_date
        changed.append("hearing_date")
    if template_id is not _UNCHANGED or template_revision is not _UNCHANGED:
        new_id = hearing.template_id if template_id is _UNCHANGED else template_id
        new_revision = hearing.template_revision if template_revision is _UNCHANGED else template_revision
        if new_id is None:
            new_revision = None
        if (new_id, new_revision) != (hearing.template_id, hearing.template_revision):
            hearing.template_id, hearing.template_revision = new_id, new_revision
            changed.append("template")
    if changed:
        hearing.updated_datetime = hearing.last_activity_at = _now()
        session.add(hearing)
    session.commit()
    return changed


class TemplateNotAvailable(Exception):
    """The template is not one the judge can choose now (switched off, a draft, in Test for a judge who is not in
    the test group, deleted, or another jurisdiction's)."""


class RevisionNotAvailable(Exception):
    """The template is available but the judge may not use that version of it."""


def resolve_pin(session: Session, jurisdiction_id: UUID, user_id: UUID, template_id: UUID, revision: str | None) -> str:
    """The revision a hearing is pinned to when it starts with ``template_id`` (DIAAT-539 AC 1.3.2, D32): the
    template must be one the judge can choose now (``available_template``: Live, or Test for the test group); with
    no ``revision`` the pin is the template's current one (``revision_of`` its file and fields, the DIAAT-339
    mechanism), with one it must be a version the judge may use (``template_version``)."""
    current = jurisdiction_templates.available_template(session, jurisdiction_id, template_id, user_id)
    if current is None:
        raise TemplateNotAvailable
    if revision is None or revision == current.revision:
        return current.revision
    if jurisdiction_templates.template_version(session, jurisdiction_id, template_id, user_id, revision) is None:
        raise RevisionNotAvailable
    return revision


TemplateState = Literal["current", "newer_available", "no_longer_offered"]


@dataclass(frozen=True)
class PinnedTemplate:
    """The template version a hearing started with. ``name`` is None when the version cannot be read any more
    (the template was deleted and its history cannot be used by this judge); ``version`` is the number of the
    saved version of the template with that revision (the highest, when a later save changed only a name), None
    when there is none."""

    id: UUID
    revision: str | None
    name: str | None
    version: int | None


def _version_number(session: Session, jurisdiction_id: UUID, template_id: UUID, revision: str) -> int | None:
    versions = session.exec(
        select(SettingVersion)
        .where(
            SettingVersion.kind == setting_history.KIND_TEMPLATE,
            SettingVersion.object_id == template_id,
            SettingVersion.jurisdiction_id == jurisdiction_id,
        )
        .order_by(col(SettingVersion.number).desc())
    ).all()
    for saved in versions:
        snapshot = saved.snapshot
        if jurisdiction_templates.revision_of(snapshot["sha256"], snapshot["fields"]) == revision:
            return saved.number
    return None


def hearing_template_state(
    session: Session, record: HearingRecord, user_id: UUID, jurisdiction_id: UUID
) -> tuple[PinnedTemplate | None, TemplateState | None]:
    """The template a hearing is pinned to and how it stands: ``current`` (the pin is the template's live
    revision), ``newer_available`` (a newer revision exists; only new hearings use it, DIAAT-539 AC 1.3.2) or
    ``no_longer_offered`` (the template was switched off or deleted: the pinned version may still be usable from
    the history). Both None for a hearing with no template."""
    if record.template_id is None:
        return None, None
    current = jurisdiction_templates.available_template(session, jurisdiction_id, record.template_id, user_id)
    pinned_revision = record.template_revision
    if current is None:
        state: TemplateState = "no_longer_offered"
    elif pinned_revision is None or current.revision == pinned_revision:
        state = "current"
    else:
        state = "newer_available"
    name = None
    if current is not None and pinned_revision in (None, current.revision):
        name = current.name
    elif pinned_revision is not None:
        pinned = jurisdiction_templates.template_version(
            session, jurisdiction_id, record.template_id, user_id, pinned_revision
        )
        name = pinned.name if pinned is not None else None
    revision = pinned_revision if pinned_revision is not None else (current.revision if current else None)
    number = _version_number(session, jurisdiction_id, record.template_id, revision) if revision else None
    return PinnedTemplate(record.template_id, revision, name, number), state


def last_template_id(session: Session, user_id: UUID, jurisdiction_id: UUID) -> UUID | None:
    """The template of the caller's most recently created hearing that has one, in this jurisdiction (the one New
    hearing preselects)."""
    return session.exec(
        select(Hearing.template_id)
        .where(
            col(Hearing.user_id) == user_id,
            col(Hearing.jurisdiction_id) == jurisdiction_id,
            col(Hearing.template_id).is_not(None),
        )
        .order_by(col(Hearing.created_datetime).desc(), col(Hearing.id).desc())
        .limit(1)
    ).first()


def _insert_for(session: Session):
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert


def touch_hearing(session: Session, hearing_id: UUID) -> None:
    """A day was added, deleted or redated: the hearing changed. Committed with the change."""
    now = _now()
    session.execute(
        sa_update(Hearing).where(col(Hearing.id) == hearing_id).values(updated_datetime=now, last_activity_at=now)
    )


def touch_activity(session: Session, hearing_id: UUID, at: datetime | None = None) -> bool:
    """Something was done in the hearing (an autosave, say): move its ``last_activity_at`` to ``at`` (now), but
    only if the one it has is older than 30 seconds, so a save every few seconds does not rewrite the row each
    time. Committed with the change. True if the row was written."""
    moment = at or _now()
    result = session.execute(
        sa_update(Hearing)
        .where(
            col(Hearing.id) == hearing_id,
            or_(col(Hearing.last_activity_at).is_(None), col(Hearing.last_activity_at) < moment - ACTIVITY_INTERVAL),
        )
        .values(last_activity_at=moment)
    )
    return result.rowcount > 0


# --- dictations (DIAAT-554 part c, D2, D20, BD-G) ----------------------------------------------------------------


def dictation_ids_of(session: Session, hearing_id: UUID, user_id: UUID) -> list[UUID]:
    """The caller's dictations linked to the hearing, newest first (BD-G: a hearing may have several; "the
    decision" is the most recently created)."""
    return list(
        session.exec(
            select(Transcription.id)
            .where(col(Transcription.hearing_id) == hearing_id, col(Transcription.user_id) == user_id)
            .order_by(col(Transcription.created_datetime).desc(), col(Transcription.id).desc())
        ).all()
    )


TranscriptionAccess = Literal["ok", "missing", "not_owner", "other_jurisdiction"]


def transcription_access(
    session: Session, transcription_id: UUID, user_id: UUID, jurisdiction_id: UUID
) -> TranscriptionAccess:
    """Whether the dictation is the caller's and was made in the jurisdiction they work in (R3, DIAAT-389,
    DIAAT-334): ``ok`` or why not. A dictation made in no jurisdiction counts as another's, as in
    ``save_transcription``. Every refusal is the same 404 to the caller."""
    row = session.exec(
        select(col(Transcription.user_id), col(Transcription.jurisdiction_id)).where(
            col(Transcription.id) == transcription_id
        )
    ).first()
    if row is None:
        return "missing"
    if row[0] != user_id:
        return "not_owner"
    if row[1] != jurisdiction_id:
        return "other_jurisdiction"
    return "ok"


def own_hearing_recorded(
    session: Session, hearing_id: UUID, user_id: UUID, jurisdiction_id: UUID, security_action: str
) -> HearingRecord | None:
    """``own_hearing``, and a refusal that is someone else's, a job from before owners, or another jurisdiction's is
    recorded (the ownership or jurisdiction event and an ``ACCESS_DENIED`` audit row: R3), for the routes of the
    dictation area. None for every refusal: the caller cannot tell them apart."""
    record = find_hearing(session, hearing_id)
    access = hearing_access(record, user_id, jurisdiction_id)
    if access in ("legacy_job", "not_owner"):
        record_ownership_violation(JOB, security_action, actor_id=user_id, object_id=hearing_id)
    elif access == "other_jurisdiction":
        record_jurisdiction_blocked(JOB, security_action, actor_id=user_id, object_id=hearing_id)
    return record if access == "ok" else None


def refuse_transcription(
    access: TranscriptionAccess, transcription_id: UUID, user_id: UUID, security_action: str
) -> None:
    """Record the refusal of a dictation that is not the caller's (the ownership or jurisdiction event, and its
    audit row). An unknown id is only a 404."""
    if access == "not_owner":
        record_ownership_violation(TRANSCRIPTION, security_action, actor_id=user_id, object_id=transcription_id)
    elif access == "other_jurisdiction":
        record_jurisdiction_blocked(TRANSCRIPTION, security_action, actor_id=user_id, object_id=transcription_id)


@dataclass(frozen=True)
class LinkOutcome:
    """What ``link_dictation`` did. ``linked``: now linked to this hearing. ``unchanged``: it already was
    (nothing written). ``elsewhere``: linked to ``other_hearing_id``, never moved silently. ``gone``: the hearing or
    the dictation no longer exists."""

    status: Literal["linked", "unchanged", "elsewhere", "gone"]
    other_hearing_id: UUID | None = None


def link_dictation(
    session: Session, record: HearingRecord, transcription_id: UUID, user_id: UUID, jurisdiction_id: UUID
) -> LinkOutcome:
    """Link the caller's dictation to the hearing, and commit: the judge has confirmed it (D2: never automatic).

    The dictation is the caller's and of this jurisdiction (the caller has checked: ``transcription_access``; the
    update below checks again, so a dictation that is not leaves nothing written). One linked to another hearing
    is not moved (``elsewhere``: unlink it first). The hearing becomes durable (it holds more than its
    recordings now) and counts as changed. A job from before hearings is stored as a hearing first
    (``_locked_for_edit``: P-5), and the hearing row is held against deletion until the commit. The write is
    conditional on the dictation being unlinked, so two requests together link it once."""
    hearing = _locked_for_edit(session, record)
    if hearing is None:
        session.rollback()
        return LinkOutcome("gone")
    linked = session.execute(
        sa_update(Transcription)
        .where(
            col(Transcription.id) == transcription_id,
            col(Transcription.user_id) == user_id,
            col(Transcription.jurisdiction_id) == jurisdiction_id,
            col(Transcription.hearing_id).is_(None),
        )
        .values(hearing_id=hearing.id)
    )
    if linked.rowcount:
        now = _now()
        session.execute(
            sa_update(Hearing)
            .where(col(Hearing.id) == hearing.id)
            .values(durable=True, updated_datetime=now, last_activity_at=now)
        )
        session.commit()
        return LinkOutcome("linked")
    current = session.exec(
        select(col(Transcription.hearing_id), col(Transcription.user_id), col(Transcription.jurisdiction_id)).where(
            col(Transcription.id) == transcription_id
        )
    ).first()
    session.rollback()
    if current is None or current[1] != user_id or current[2] != jurisdiction_id:
        return LinkOutcome("gone")
    if current[0] == record.id:
        return LinkOutcome("unchanged")
    return LinkOutcome("elsewhere", current[0])


def unlink_dictation(session: Session, record: HearingRecord, transcription_id: UUID, user_id: UUID) -> bool:
    """Unlink the caller's dictation from this hearing, and commit. The dictation stays, as its own row (D20).
    False if it was not linked to this hearing (nothing written). The hearing counts as changed."""
    unlinked = session.execute(
        sa_update(Transcription)
        .where(
            col(Transcription.id) == transcription_id,
            col(Transcription.user_id) == user_id,
            col(Transcription.hearing_id) == record.id,
        )
        .values(hearing_id=None)
    )
    if not unlinked.rowcount:
        session.rollback()
        return False
    touch_hearing(session, record.id)
    session.commit()
    return True


def store_for_dictation(session: Session, record: HearingRecord) -> UUID | None:
    """The id of the stored hearing a new dictation can be linked to, as the caller's ``own_hearing_recorded``
    found it (a job from before hearings is stored first, P-5), or None if it is gone meanwhile: the dictation is
    then saved unlinked, never lost. Commits."""
    hearing = _locked_for_edit(session, record)
    hearing_id = hearing.id if hearing is not None else None
    session.commit()
    return hearing_id


def settle_new_dictation(session: Session, hearing_id: UUID) -> None:
    """A dictation was submitted into the hearing: it is durable now and was active just now (``touch_activity``).
    Commits."""
    session.execute(
        sa_update(Hearing).where(col(Hearing.id) == hearing_id, col(Hearing.durable).is_(False)).values(durable=True)
    )
    touch_activity(session, hearing_id)
    session.commit()


# --- the workspace: notes, My notes and Details answers kept with the hearing (DIAAT-554 part d, D30) ---------------

# The most a workspace body may be (413 ``workspace_too_large``): a long day's dictation and notes are a few
# megabytes, so this is far above anything real and far below what a request should be allowed to ask of a worker.
MAX_WORKSPACE_BYTES = 8 * 1024 * 1024
# Tags that end a line of text: "<p>a</p><p>b</p>" is two words, not "ab". A tag's body excludes "<" as well as ">":
# with ``[^>]*`` a note of nothing but "<" (or "<p<p...") makes every "<" scan to the end of the text, which is
# quadratic (40k characters took a second, and the body may be 8 MB). Without "<" a scan stops at the next "<", so
# the patterns are linear whatever the text is; a "<" that never closes is left as text.
_BLOCK_TAG = re.compile(r"</?(?:p|div|br|li|ul|ol|h[1-6]|tr|td|th|blockquote|pre|hr|table)\b[^<>]*>", re.IGNORECASE)
_ANY_TAG = re.compile(r"<[^<>]*>")


@dataclass(frozen=True)
class WorkspaceCounts:
    """What a workspace holds, as the numbers the hearing list shows: never any text."""

    words: int
    sections: int
    has_content: bool


def _words_in_html(notes: object) -> int:
    """The words of an editor's HTML with its tags removed (a block tag or a line break separates words)."""
    if not isinstance(notes, str) or not notes:
        return 0
    text = html.unescape(_ANY_TAG.sub("", _BLOCK_TAG.sub(" ", notes)))
    return len(text.split())


def _has_value(value: object) -> bool:
    """Whether an answer is one: not missing, not blank text, not an empty list (the web's ``hasAnswers``)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | tuple):
        return len(value) > 0
    if isinstance(value, dict):
        return any(_has_value(item) for item in value.values())
    return True


def _has_answers(values: object) -> bool:
    return isinstance(values, dict) and any(_has_value(value) for value in values.values())


def workspace_counts(transcript: object, form_data: object) -> WorkspaceCounts:
    """The counts a workspace is saved with (``notes_words``, ``notes_sections``, ``has_content``).

    ``words`` is the words of every dictated entry's ``text`` plus the words of ``form_data.notes`` with its tags
    removed; ``sections`` the number of section tags holding at least one entry with text; ``has_content`` is true
    when any entry has text, the notes have words, or any answer (``form_data.template.values``, and the answers
    kept from other templates, ``form_data.keptAnswers``, which are the judge's work too) is given. Shapes it does not
    know count for nothing rather than failing a save: the API keeps both bodies as they are given."""
    words = 0
    sections = 0
    if isinstance(transcript, dict):
        for entries in transcript.values():
            if not isinstance(entries, list):
                continue
            section_has_text = False
            for entry in entries:
                text = entry.get("text") if isinstance(entry, dict) else None
                if isinstance(text, str) and (count := len(text.split())):
                    words += count
                    section_has_text = True
            sections += section_has_text
    notes_words = 0
    answered = False
    if isinstance(form_data, dict):
        notes_words = _words_in_html(form_data.get("notes"))
        template = form_data.get("template")
        answered = (isinstance(template, dict) and _has_answers(template.get("values"))) or _has_answers(
            form_data.get("keptAnswers")
        )
    total = words + notes_words
    return WorkspaceCounts(words=total, sections=sections, has_content=bool(total) or answered)


def get_workspace(session: Session, hearing_id: UUID) -> HearingWorkspace | None:
    """The hearing's workspace, bodies included, or None before its first save."""
    return session.get(HearingWorkspace, hearing_id)


def has_workspace(session: Session, hearing_id: UUID) -> bool:
    """Whether the hearing has a workspace: its key only, no body is read."""
    return (
        session.exec(
            select(col(HearingWorkspace.hearing_id)).where(col(HearingWorkspace.hearing_id) == hearing_id)
        ).first()
        is not None
    )


@dataclass(frozen=True)
class WorkspaceSaved:
    """What ``save_workspace`` did. ``created``: this save made the row. ``conflict``: ``base_revision`` was not the
    stored one and nothing was written (``revision`` is the stored one, None when there is no row). ``gone``: the
    hearing was deleted meanwhile and nothing was written."""

    status: Literal["saved", "conflict", "gone"]
    created: bool = False
    revision: int | None = None
    saved_at: datetime | None = None


def save_workspace(
    session: Session,
    record: HearingRecord,
    user_id: UUID,
    jurisdiction_id: UUID,
    transcript: dict,
    form_data: dict,
    base_revision: int | None = None,
) -> WorkspaceSaved:
    """Create or replace the hearing's workspace, and commit.

    The caller has checked that the hearing is the caller's. A job from before hearings is stored as a hearing first
    (P-5, which commits), then the share lock on the jurisdiction's document content is taken, as ``upsert_live_draft``
    takes it, and held until the commit: a Legal Text Manager deleting a list item checks that no unfinished decision
    has chosen it, and a save not serialised against that check could record a choice the deletion has just removed.
    Without ``base_revision`` the last write wins, as ``PUT /live-draft`` does; with
    one the write happens only if it is the stored revision (a compare-and-set in the ``UPDATE``, so two saves from
    two tabs cannot both succeed), else nothing is written and the stored revision is returned. The first save is
    revision 0 and each later one adds 1; the first after a clear goes on from the cleared one's
    (``Hearing.workspace_revision``), so a tab that still holds what was cleared is refused. The hearing becomes durable (it holds the judge's own work now, and
    never reverts) and counts as active (``touch_activity``). The three counts are written with the bodies."""
    if not record.stored:
        store_unstored_hearing(session, record)
    # The counts are worked out before the lock is taken: it is held until the commit, so nothing slow goes under it.
    counts = workspace_counts(transcript, form_data)
    content_loader.share_document_content(session, jurisdiction_id)
    now = _now()
    values: dict[str, Any] = {
        "transcript": transcript,
        "form_data": form_data,
        "notes_words": counts.words,
        "notes_sections": counts.sections,
        "has_content": counts.has_content,
        "updated_datetime": now,
        "updated_by": user_id,
    }
    created = False
    revision: int | None = None
    for _attempt in range(3):
        update = sa_update(HearingWorkspace).where(col(HearingWorkspace.hearing_id) == record.id)
        if base_revision is not None:
            update = update.where(col(HearingWorkspace.revision) == base_revision)
        revision = session.execute(
            update.values(**values, revision=col(HearingWorkspace.revision) + 1).returning(
                col(HearingWorkspace.revision)
            )
        ).scalar_one_or_none()
        if revision is not None:
            break
        stored = session.exec(
            select(col(HearingWorkspace.revision)).where(col(HearingWorkspace.hearing_id) == record.id)
        ).first()
        if base_revision is not None:
            # A row with another revision, or a revision asked for where there is no row (cleared in another tab).
            session.rollback()
            return WorkspaceSaved("conflict", revision=stored)
        if stored is not None:
            # No revision named and the update matched nothing, yet a row is there now: another first save committed
            # between the update and this read. Last write wins, so go round and replace it; this is never a conflict.
            continue
        # Read under a lock, so a clear cannot move it on between here and the insert.
        first_revision = session.execute(
            select(col(Hearing.workspace_revision)).where(col(Hearing.id) == record.id).with_for_update(key_share=True)
        ).scalar_one_or_none()
        if first_revision is None:  # the hearing was deleted meanwhile
            session.rollback()
            return WorkspaceSaved("gone")
        try:
            inserted = session.execute(
                _insert_for(session)(HearingWorkspace.__table__)
                .values(hearing_id=record.id, revision=first_revision, created_datetime=now, **values)
                .on_conflict_do_nothing(index_elements=["hearing_id"])
            )
        except IntegrityError:  # the hearing was deleted meanwhile (the foreign key)
            session.rollback()
            return WorkspaceSaved("gone")
        if inserted.rowcount:
            created, revision = True, first_revision
            break
        # Another save of the first one got there between the update and the insert: go round and replace it.
    if revision is None:  # pragma: no cover - only if a clear removed the row again and again meanwhile
        session.rollback()
        return WorkspaceSaved("conflict")
    session.execute(
        sa_update(Hearing).where(col(Hearing.id) == record.id, col(Hearing.durable).is_(False)).values(durable=True)
    )
    touch_activity(session, record.id, now)
    session.commit()
    return WorkspaceSaved("saved", created=created, revision=revision, saved_at=now)


class WorkspaceRaced(Exception):
    """A first save of the hearing's workspace was made while ``put_answers`` was making one: nothing was written."""


def lock_workspace(session: Session, hearing_id: UUID, jurisdiction_id: UUID) -> HearingWorkspace | None:
    """Hold the hearing's workspace still until the caller commits, as ``save_workspace`` does: the share lock on the
    jurisdiction's document content first, then the workspace row, read again from the database (``populate_existing``:
    never an earlier read of it this session holds). ``None`` when the hearing has no workspace (a first save may make one
    meanwhile: ``put_answers`` says so). Taken before any decision row, as deleting a hearing takes them, so the two never
    wait for each other."""
    content_loader.share_document_content(session, jurisdiction_id)
    return session.exec(
        select(HearingWorkspace)
        .where(col(HearingWorkspace.hearing_id) == hearing_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def lock_template_pin(session: Session, record: HearingRecord, *, lock: bool = True) -> HearingRecord:
    """``record`` with the template pin the hearing has now, its row held so the pin cannot change until the caller
    commits (``edit_hearing`` takes the same lock, and so does a first save of the workspace before it inserts one).
    Taken after the workspace and the decision row, the order every decision write already takes the hearing row in
    (``touch_activity``). ``lock=False`` reads it afresh without holding it: for a request about to insert the decision,
    which takes the hearing row after that insert, as every first decision write does. A job from before hearings has no
    row: the record as it is."""
    query = select(Hearing).where(col(Hearing.id) == record.id).execution_options(populate_existing=True)
    hearing = session.exec(query.with_for_update(key_share=True) if lock else query).first()
    if hearing is None:
        return record
    return replace(record, template_id=hearing.template_id, template_revision=hearing.template_revision)


def workspace_exists(session: Session, hearing_id: UUID) -> bool:
    """Whether the hearing has a workspace now, read from the database (no lock taken, nothing this session holds)."""
    return (
        session.execute(
            select(col(HearingWorkspace.hearing_id)).where(col(HearingWorkspace.hearing_id) == hearing_id)
        ).first()
        is not None
    )


def put_answers(
    session: Session,
    record: HearingRecord,
    user_id: UUID,
    jurisdiction_id: UUID,
    changes: dict[str, Any],
    *,
    now: datetime | None = None,
    had_workspace: bool | None = None,
) -> int | None:
    """Change some of the hearing's Details answers (``form_data.template.values``) in the caller's transaction, without
    committing: a decision restore puts a version's answers back (DIAAT-543 AC 5.1.3) and commits them with its version.

    ``changes`` is tag to answer, ``None`` to clear it. Every other answer, the template it is for, the notes and the
    dictation stay as they are. The workspace is locked and read fresh first (``lock_workspace``; the caller should have
    locked it before reading what it compares, and this takes the same locks again). The workspace's revision goes up by
    one, as for any save, so a tab that read before is refused and puts its own changes on top. A hearing with no
    workspace is given one holding only these answers; if a first save makes one meanwhile, ``WorkspaceRaced`` and
    nothing is written. ``had_workspace`` is whether the caller's earlier ``lock_workspace`` found one: a workspace made
    (or gone) since is ``WorkspaceRaced`` too, as the caller compared answers it no longer holds. Returns the new revision;
    ``None`` when nothing changed."""
    moment = now or _now()
    if had_workspace is False and workspace_exists(session, record.id):
        # One appeared since the caller looked: refused before its row is locked. The caller holds the hearing row by
        # now (a restore), and a clear of that new workspace holds it while it waits for the hearing row: locking it here
        # would wait on that clear while it waits on the caller, a deadlock.
        raise WorkspaceRaced
    workspace = lock_workspace(session, record.id, jurisdiction_id)
    if had_workspace is not None and (workspace is not None) != had_workspace:
        raise WorkspaceRaced
    form_data = (
        copy.deepcopy(workspace.form_data) if workspace is not None and isinstance(workspace.form_data, dict) else {}
    )
    template = form_data.get("template")
    template = dict(template) if isinstance(template, dict) else {}
    values = template.get("values")
    values = dict(values) if isinstance(values, dict) else {}
    before = dict(values)
    for tag, value in changes.items():
        if value is None:
            values.pop(tag, None)
        else:
            values[tag] = copy.deepcopy(value)
    if values == before:
        return None
    if not template.get("id") and record.template_id is not None:
        template["id"] = str(record.template_id)
        if record.template_revision:
            template["revision"] = record.template_revision
    template["values"] = values
    form_data["template"] = template
    transcript = workspace.transcript if workspace is not None else {}
    counts = workspace_counts(transcript, form_data)
    written = {
        "form_data": form_data,
        "notes_words": counts.words,
        "notes_sections": counts.sections,
        "has_content": counts.has_content,
        "updated_datetime": moment,
        "updated_by": user_id,
    }
    if workspace is None:
        first = session.execute(
            select(col(Hearing.workspace_revision)).where(col(Hearing.id) == record.id).with_for_update(key_share=True)
        ).scalar_one()
        inserted = session.execute(
            _insert_for(session)(HearingWorkspace.__table__)
            .values(hearing_id=record.id, transcript={}, revision=first, created_datetime=moment, **written)
            .on_conflict_do_nothing(index_elements=["hearing_id"])
        )
        if not inserted.rowcount:
            raise WorkspaceRaced
        revision = first
    else:
        revision = session.execute(
            sa_update(HearingWorkspace)
            .where(col(HearingWorkspace.hearing_id) == record.id)
            .values(**written, revision=col(HearingWorkspace.revision) + 1)
            .returning(col(HearingWorkspace.revision))
        ).scalar_one()
        session.expire(workspace)
    touch_activity(session, record.id, moment)
    return revision


def delete_workspace(session: Session, hearing_id: UUID) -> bool:
    """Delete the hearing's workspace (the judge's own clear), and commit. False if there was none: clearing is
    idempotent. The hearing stays durable and counts as changed, and keeps the revision the next workspace starts at:
    one that no tab can have read (started again at 0, a tab with the cleared revision 0 could write over new notes)."""
    cleared = session.execute(
        sa_delete(HearingWorkspace)
        .where(col(HearingWorkspace.hearing_id) == hearing_id)
        .returning(col(HearingWorkspace.revision))
    ).scalar_one_or_none()
    if cleared is None:
        session.rollback()
        return False
    session.execute(sa_update(Hearing).where(col(Hearing.id) == hearing_id).values(workspace_revision=cleared + 1))
    touch_hearing(session, hearing_id)
    session.commit()
    return True


def _in_hearing(hearing_id: UUID):
    return or_(
        col(SpeechBatchJob.hearing_id) == hearing_id,
        and_(col(SpeechBatchJob.id) == hearing_id, col(SpeechBatchJob.hearing_id).is_(None)),
    )


def days_of(session: Session, hearing_id: UUID, *, transcripts: bool = True) -> list[SpeechBatchJob]:
    query = select(SpeechBatchJob).where(_in_hearing(hearing_id))
    if not transcripts:
        query = query.options(*without_transcripts())
    return order_days(list(session.exec(query).all()))


def day_count(session: Session, hearing_id: UUID) -> int:
    return session.exec(select(func.count(SpeechBatchJob.id)).where(_in_hearing(hearing_id))).one()  # type: ignore[arg-type]


@dataclass(frozen=True)
class HearingEntry:
    hearing: HearingRecord
    days: list[SpeechBatchJob]


def list_hearings_paginated(
    session: Session, user_id: UUID, jurisdiction_id: UUID, *, limit: int, offset: int
) -> tuple[list[HearingEntry], int]:
    """One user's hearings in one jurisdiction, the one with the latest upload first, each with its days
    in order and without their transcripts."""
    key = func.coalesce(SpeechBatchJob.hearing_id, SpeechBatchJob.id)
    mine = (col(SpeechBatchJob.user_id) == user_id, col(SpeechBatchJob.jurisdiction_id) == jurisdiction_id)
    total = session.exec(select(func.count(distinct(key))).where(*mine)).one()
    latest = func.max(SpeechBatchJob.created_datetime)
    keys = [
        row[0]
        for row in session.exec(
            select(key, latest)
            .where(*mine)
            .group_by(key)
            .order_by(latest.desc(), key.desc())
            .limit(limit)
            .offset(offset)
        ).all()
    ]
    if not keys:
        return [], total
    days: dict[UUID, list[SpeechBatchJob]] = {k: [] for k in keys}
    query = select(SpeechBatchJob).options(*without_transcripts(raiseload=True)).where(*mine, key.in_(keys))
    for job in session.exec(query).all():
        days[hearing_of(job)].append(job)
    stored = {h.id: _record(h) for h in session.exec(select(Hearing).where(col(Hearing.id).in_(keys))).all()}
    entries = []
    for k in keys:
        ordered = order_days(days[k])
        if not ordered:  # deleted since the page was read
            continue
        entries.append(HearingEntry(stored.get(k) or _unstored(ordered[0]), ordered))
    return entries, total


def has_linked_dictations(session: Session, hearing_id: UUID) -> bool:
    """Whether a dictation is linked to the hearing (D2: a judge linked it, so the link is theirs to remove)."""
    return (
        session.exec(select(col(Transcription.id)).where(col(Transcription.hearing_id) == hearing_id).limit(1)).first()
        is not None
    )


# --- match suggestions (DIAAT-554 part e, D5) --------------------------------------------------------------------

MATCH_LIMIT = 10
MatchRecordingState = Literal["none", "processing", "completed", "failed", "partial"]


@dataclass(frozen=True)
class HearingMatch:
    """One of the caller's hearings whose case reference equals the one typed, once both are normalised (D5). Counts and
    dates only; the transcript is never read."""

    hearing_id: UUID
    case_reference: str | None
    day_count: int
    # One date per recording day, oldest first (``day_date``): the web numbers the next day by date (``places_of``).
    day_dates: list[date]
    recording_state: MatchRecordingState
    has_dictation: bool
    created_at: datetime


def _utc(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.min.replace(tzinfo=UTC)
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _match_candidates(
    session: Session, user_id: UUID, jurisdiction_id: UUID, key: str, exclude: UUID | None
) -> list[HearingRecord]:
    """The caller's hearings in this jurisdiction whose normalised reference is ``key``: those with the key stored, those
    with none stored yet (not backfilled: the key is worked out from the reference the judge sees, never written
    back), and the one-day hearings of jobs from before hearings (P-5: a job with no ``hearing_id``)."""
    mine = (col(Hearing.user_id) == user_id, col(Hearing.jurisdiction_id) == jurisdiction_id)
    found: dict[UUID, HearingRecord] = {
        hearing.id: _record(hearing)
        for hearing in session.exec(select(Hearing).where(*mine, col(Hearing.reference_key) == key)).all()
    }
    unkeyed = list(session.exec(select(Hearing).where(*mine, col(Hearing.reference_key).is_(None))).all())
    if unkeyed:
        names = _days_file_names(session, [hearing.id for hearing in unkeyed])
        for hearing in unkeyed:
            if reference_key_of((hearing.metadata_ or {}).get("case_reference"), names[hearing.id]) == key:
                found[hearing.id] = _record(hearing)
    legacy = [
        job
        for job in session.exec(
            select(SpeechBatchJob)
            .options(*without_transcripts(raiseload=True))
            .where(
                col(SpeechBatchJob.user_id) == user_id,
                col(SpeechBatchJob.jurisdiction_id) == jurisdiction_id,
                col(SpeechBatchJob.hearing_id).is_(None),
            )
        ).all()
        if normalise_reference(hearing_case_reference((job.metadata_ or {}).get("case_reference"), [job])) == key
    ]
    if legacy:
        # A hearing row of the job's own id (the job was stored since) is the hearing; its key decides, not the job's.
        stored_ids = set(session.exec(select(Hearing.id).where(col(Hearing.id).in_([job.id for job in legacy]))).all())
        for job in legacy:
            if job.id not in stored_ids:
                found[job.id] = _unstored(job)
    return [record for record in found.values() if record.id != exclude]


def find_matches(
    session: Session,
    user_id: UUID,
    jurisdiction_id: UUID,
    case_reference: str,
    *,
    exclude: UUID | None = None,
    recordings_enabled: bool = True,
    dictation_enabled: bool = True,
) -> list[HearingMatch]:
    """The caller's own hearings in this jurisdiction that a case reference matches (D5: trim, case-fold, ignore spacing
    and punctuation), newest first, at most ``MATCH_LIMIT``. Nothing is written and nothing is merged: the judge
    chooses. Another judge's hearing, or one in another jurisdiction, is never a candidate (the queries are by owner and
    jurisdiction), so it is not even counted. ``exclude`` is the hearing being edited. A reference that normalises to
    nothing matches nothing. With ``recordings_enabled`` False a hearing that has a recording day is left out (the
    recording area's 404, DIAAT-334); with ``dictation_enabled`` False no hearing says it has a dictation (R4)."""
    key = normalise_reference(case_reference)
    if key is None:
        return []
    candidates = _match_candidates(session, user_id, jurisdiction_id, key, exclude)
    if not candidates:
        return []
    ids = [record.id for record in candidates]
    days: dict[UUID, list[SpeechBatchJob]] = {record_id: [] for record_id in ids}
    query = (
        select(SpeechBatchJob)
        .options(*without_transcripts(raiseload=True))
        .where(
            col(SpeechBatchJob.user_id) == user_id,
            col(SpeechBatchJob.jurisdiction_id) == jurisdiction_id,
            or_(
                col(SpeechBatchJob.hearing_id).in_(ids),
                and_(col(SpeechBatchJob.id).in_(ids), col(SpeechBatchJob.hearing_id).is_(None)),
            ),
        )
    )
    for job in session.exec(query).all():
        days[hearing_of(job)].append(job)
    chosen = [record for record in candidates if recordings_enabled or not days[record.id]]
    chosen.sort(key=lambda record: (_utc(record.created_datetime), str(record.id)), reverse=True)
    chosen = chosen[:MATCH_LIMIT]
    with_dictation: set[UUID] = set()
    if chosen and dictation_enabled:
        with_dictation = {
            hearing_id
            for hearing_id in session.exec(
                select(distinct(Transcription.hearing_id)).where(
                    col(Transcription.hearing_id).in_([record.id for record in chosen]),
                    col(Transcription.user_id) == user_id,
                )
            ).all()
            if hearing_id is not None
        }
    matches = []
    for record in chosen:
        ordered = order_days(days[record.id])
        stored = record.metadata.get("case_reference") or (
            (ordered[0].metadata_ or {}).get("case_reference") if ordered else None
        )
        shown = hearing_case_reference(stored, ordered)
        matches.append(
            HearingMatch(
                hearing_id=record.id,
                case_reference=shown if isinstance(shown, str) else None,
                day_count=len(ordered),
                day_dates=[day_date(day) for day in ordered],
                recording_state=hearing_status(ordered) if ordered else "none",
                has_dictation=record.id in with_dictation,
                created_at=_utc(record.created_datetime),
            )
        )
    return matches


@dataclass(frozen=True)
class HearingDeletion:
    """What deleting a hearing took with it, for the ``hearing.delete`` audit row (controlled values only, never a
    reference): whether it had a workspace (notes, My notes, answers), whether it had a decision, and how many
    dictations were unlinked (kept, as their own rows in the list: BD-F)."""

    workspace: bool
    decision: bool
    dictations_unlinked: int

    def as_detail(self) -> dict[str, object]:
        return {
            "workspace": self.workspace,
            "decision": self.decision,
            "dictations_unlinked": self.dictations_unlinked,
        }


def delete_hearing_records(session: Session, hearing_id: UUID) -> HearingDeletion | None:
    """Delete the hearing and what belongs to it, once every day is gone (D4, backend-18), and commit. None, with
    nothing changed, if a day is left or was added meanwhile (the foreign key refuses the delete).

    One transaction: the workspace is deleted (it would go with the row by ON DELETE CASCADE; done here so the
    answer does not depend on the database enforcing it), the hearing's dictations are unlinked, not deleted (the
    submitted document and its blob stay, BD-F), and then the hearing row. The stored decision (DIAAT-562) and its
    versions go with the hearing too (D4: the confirm says the decision draft is permanently deleted); they would go by
    ``ON DELETE CASCADE``, and are deleted here as the workspace is, so the answer does not depend on the database
    enforcing it, and ``decision`` reports whether there was one. Days are never deleted here: the caller deletes them
    first and only then asks for this."""
    if day_count(session, hearing_id):
        return None
    try:
        workspace = bool(
            session.execute(sa_delete(HearingWorkspace).where(col(HearingWorkspace.hearing_id) == hearing_id)).rowcount
        )
        # The decision row is locked before its versions are deleted: a save holds it while it writes into the working
        # version, so taking them in the same order (workspace, decision, versions) means the two never wait on each other.
        decision_id = session.exec(
            select(col(HearingDecision.id)).where(col(HearingDecision.hearing_id) == hearing_id).with_for_update()
        ).first()
        if decision_id is not None:
            session.execute(
                sa_delete(HearingDecisionVersion).where(col(HearingDecisionVersion.decision_id) == decision_id)
            )
            session.execute(sa_delete(HearingDecision).where(col(HearingDecision.id) == decision_id))
        unlinked = (
            session.execute(
                sa_update(Transcription).where(col(Transcription.hearing_id) == hearing_id).values(hearing_id=None)
            ).rowcount
            or 0
        )
        session.execute(sa_delete(Hearing).where(col(Hearing.id) == hearing_id))
        session.commit()
    except IntegrityError:
        session.rollback()
        return None
    return HearingDeletion(workspace=workspace, decision=decision_id is not None, dictations_unlinked=unlinked)


def delete_hearing_if_empty(session: Session, hearing_id: UUID, *, force: bool = False) -> bool:
    """Delete the hearing row once no day is left, unless it holds more than its days. False if a day is left (or
    was added meanwhile: the foreign key refuses the delete), and, unless ``force``, if the hearing is durable
    (made by New hearing, linked, submitted into or saved to), has a workspace or has a dictation linked: deleting
    the last day of such a hearing must not take the judge's notes (the workspace goes with the row by ON DELETE
    CASCADE) or unlink their dictations (SET NULL). Only an explicit delete of the hearing passes ``force`` (and
    then it is ``delete_hearing_records``); a day is never forced away.

    What it holds is read under a lock on the row, kept until the delete commits: a first save, a link or a new day
    that is under way is waited for and then seen, and one that starts later finds the hearing gone."""
    if day_count(session, hearing_id):
        return False
    if force:
        return delete_hearing_records(session, hearing_id) is not None
    durable = session.execute(
        select(col(Hearing.durable)).where(col(Hearing.id) == hearing_id).with_for_update()
    ).scalar_one_or_none()
    if durable is not None and (
        durable
        or day_count(session, hearing_id)
        or has_workspace(session, hearing_id)
        or has_linked_dictations(session, hearing_id)
    ):
        session.rollback()  # lets go of the row
        return False
    try:
        session.execute(sa_delete(Hearing).where(col(Hearing.id) == hearing_id))
        session.commit()
    except IntegrityError:
        session.rollback()
        return False
    return True


@dataclass(frozen=True)
class BackfillReport:
    """What ``backfill_reference_keys`` found. Counts only: a reference is a case number, and a report is
    pasted into tickets. ``hearings`` are the ones with no key yet that were looked at (up to the limit);
    ``ambiguous_groups`` are the (user, jurisdiction, key) groups of two or more hearings, counting those that
    already had the key: they are reported and never merged or linked (D2)."""

    dry_run: bool
    hearings: int = 0
    with_reference: int = 0
    without_reference: int = 0
    written: int = 0
    ambiguous_groups: int = 0
    ambiguous_hearings: int = 0
    largest_group: int = 0
    # DIAAT-554 (part c): the same for dictations (``transcription`` rows with no ``reference_key``), whose key is
    # derived from the title (``reference_key_of_title``). Counts only, and nothing is linked.
    dictations: int = 0
    dictations_with_reference: int = 0
    dictations_without_reference: int = 0
    dictations_written: int = 0


def _days_file_names(session: Session, hearing_ids: list[UUID]) -> dict[UUID, list[object]]:
    names: dict[UUID, list[object]] = {hearing_id: [] for hearing_id in hearing_ids}
    rows = session.exec(
        select(col(SpeechBatchJob.hearing_id), col(SpeechBatchJob.metadata_)).where(
            col(SpeechBatchJob.hearing_id).in_(hearing_ids)
        )
    ).all()
    for hearing_id, metadata in rows:
        names[hearing_id].append((metadata or {}).get("audio_file_name"))
    return names


def backfill_reference_keys(
    session: Session, *, dry_run: bool = False, limit: int | None = None, batch_size: int = BACKFILL_BATCH
) -> BackfillReport:
    """Give each hearing with no ``reference_key`` the key of the case reference its judge sees (the stored one,
    or the case number in a recorder's file name for an old automatic one, DIAAT-459).

    Writes only ``reference_key``, never anything else of the hearing, in batches committed one by one. It is
    resumable and idempotent: it reads only hearings with a NULL key, in order of id, and a second run finds
    only those that have no reference to normalise. ``dry_run`` writes nothing. It never links, merges or
    deletes (D2).

    It then does the same for dictations (``backfill_dictation_keys``), after the hearings, with the same
    ``limit`` for each; their counts are in the same report."""
    groups: Counter[tuple[UUID, UUID, str]] = Counter()
    for user_id, jurisdiction_id, key, count in session.execute(
        select(Hearing.user_id, Hearing.jurisdiction_id, Hearing.reference_key, func.count(Hearing.id))
        .where(col(Hearing.reference_key).is_not(None), col(Hearing.user_id).is_not(None))
        .group_by(Hearing.user_id, Hearing.jurisdiction_id, Hearing.reference_key)
    ).all():
        groups[(user_id, jurisdiction_id, key)] += count

    seen = with_reference = without_reference = written = 0
    last_id: UUID | None = None
    while limit is None or seen < limit:
        size = batch_size if limit is None else min(batch_size, limit - seen)
        query = select(Hearing).where(col(Hearing.reference_key).is_(None)).order_by(col(Hearing.id)).limit(size)
        if last_id is not None:
            query = query.where(col(Hearing.id) > last_id)
        batch = list(session.exec(query).all())
        if not batch:
            break
        last_id = batch[-1].id
        seen += len(batch)
        names = _days_file_names(session, [hearing.id for hearing in batch])
        updates = []
        for hearing in batch:
            key = reference_key_of((hearing.metadata_ or {}).get("case_reference"), names[hearing.id])
            if key is None:
                without_reference += 1
                continue
            with_reference += 1
            updates.append({"b_id": hearing.id, "b_key": key})
            if hearing.user_id is not None:
                groups[(hearing.user_id, hearing.jurisdiction_id, key)] += 1
        if updates and not dry_run:
            table = Hearing.__table__  # Core, not ORM: an executemany of plain parameters, no per-row object work
            session.execute(
                sa_update(table)
                .where(table.c.id == bindparam("b_id"), table.c.reference_key.is_(None))
                .values(reference_key=bindparam("b_key")),
                updates,
            )
            written += len(updates)
        session.commit()  # also ends the read transaction, so no batch holds a snapshot of the next

    ambiguous = [count for count in groups.values() if count > 1]
    dictations, dictations_with, dictations_without, dictations_written = backfill_dictation_keys(
        session, dry_run=dry_run, limit=limit, batch_size=batch_size
    )
    return BackfillReport(
        dry_run=dry_run,
        hearings=seen,
        with_reference=with_reference,
        without_reference=without_reference,
        written=written,
        ambiguous_groups=len(ambiguous),
        ambiguous_hearings=sum(ambiguous),
        largest_group=max(ambiguous, default=0),
        dictations=dictations,
        dictations_with_reference=dictations_with,
        dictations_without_reference=dictations_without,
        dictations_written=dictations_written,
    )


def backfill_dictation_keys(
    session: Session, *, dry_run: bool = False, limit: int | None = None, batch_size: int = BACKFILL_BATCH
) -> tuple[int, int, int, int]:
    """Give each dictation with no ``reference_key`` the key of its title (``reference_key_of_title``), in batches
    committed one by one, by id, reading only the id and the title. Writes only ``reference_key`` and never
    overwrites one. It never links a dictation to a hearing (D2): the key only lets a judge be offered the
    dictation. Returns (looked at, with a reference, with no reference, written): a title with no ``": "`` and a
    dictation with no title have none and are left empty."""
    seen = with_reference = without_reference = written = 0
    last_id: UUID | None = None
    while limit is None or seen < limit:
        size = batch_size if limit is None else min(batch_size, limit - seen)
        query = (
            select(col(Transcription.id), col(Transcription.title))
            .where(col(Transcription.reference_key).is_(None))
            .order_by(col(Transcription.id))
            .limit(size)
        )
        if last_id is not None:
            query = query.where(col(Transcription.id) > last_id)
        batch = list(session.exec(query).all())
        if not batch:
            break
        last_id = batch[-1][0]
        seen += len(batch)
        updates = []
        for transcription_id, title in batch:
            key = reference_key_of_title(title)
            if key is None:
                without_reference += 1
                continue
            with_reference += 1
            updates.append({"b_id": transcription_id, "b_key": key})
        if updates and not dry_run:
            table = Transcription.__table__
            session.execute(
                sa_update(table)
                .where(table.c.id == bindparam("b_id"), table.c.reference_key.is_(None))
                .values(reference_key=bindparam("b_key")),
                updates,
            )
            written += len(updates)
        session.commit()
    return seen, with_reference, without_reference, written


def format_backfill_report(report: BackfillReport) -> str:
    return "\n".join(
        (
            "Dry run: nothing was written." if report.dry_run else "Reference keys written.",
            f"Hearings without a key looked at: {report.hearings}",
            f"  with a reference to normalise: {report.with_reference}",
            f"  without a reference (left empty): {report.without_reference}",
            f"Keys written: {report.written}",
            (
                f"Groups of hearings sharing a key for one user and jurisdiction: {report.ambiguous_groups}"
                f" ({report.ambiguous_hearings} hearings, largest {report.largest_group}). Never merged or linked."
            ),
            f"Dictations without a key looked at: {report.dictations}",
            f"  with a reference in the title: {report.dictations_with_reference}",
            f"  with no reference in the title (left empty): {report.dictations_without_reference}",
            f"Dictation keys written: {report.dictations_written}. A key only suggests a match; nothing is linked.",
        )
    )


def run(argv: list[str], session: Session) -> str:
    parser = argparse.ArgumentParser(prog="python -m transcribe_api.domain.hearings", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backfill = commands.add_parser(
        "backfill-reference-keys",
        help="fill the normalised case reference of hearings that have none (writes only that column)",
    )
    backfill.add_argument("--dry-run", action="store_true", help="count and report; write nothing")
    backfill.add_argument("--json", action="store_true", help="as JSON")
    backfill.add_argument("--limit", type=int, help="look at no more than this many hearings, and this many dictations")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    report = backfill_reference_keys(session, dry_run=args.dry_run, limit=args.limit)
    return json.dumps(asdict(report), indent=2) if args.json else format_backfill_report(report)


def main(argv: list[str] | None = None) -> int:
    from transcribe_api.runtime.db_connection import get_engine

    with Session(get_engine()) as session:
        print(run(sys.argv[1:] if argv is None else argv, session))
    return 0


if __name__ == "__main__":
    sys.exit(main())

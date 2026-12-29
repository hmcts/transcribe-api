"""A jurisdiction's uploaded Word templates (DIAAT-344): what the admin area does.

The file and its fields are checked here (documents/uploaded_templates.py); the routes
are in api/routes_dictation_privileged.py (SystemAdministrator: managing them and,
DIAAT-346, previewing them) and api/routes_jurisdictions.py (the judges' list). Errors
are jurisdictions_admin's, so the admin routes map them the same way: a refusal 400,
an unknown template 404, a change made meanwhile 409.

DIAAT-347: a template goes from draft to the jurisdiction's test group to all its
judges (``stage``), live only with the service lead's sign-off (set_stage).

DIAAT-348: every save is kept as a version (setting_history.py), and an earlier one's
content can be saved again (restore_template).

DIAAT-336: a jurisdiction's admin can share a complete template as a base; an admin of
any jurisdiction can then start a template of their own from a copy of it
(add_from_base) and change its fields there. The copy is theirs: later changes to the
shared one do not change it.

DIAAT-339: a judge's work is not disrupted by changes to a template. A document is
filled once, when it is submitted, and kept as it was made. A draft keeps the version of
the template it was started with (its ``revision``): submitting it fills that version
from the history, even once the template has changed or been switched off, provided
the judge could choose that version (template_version).

DIAAT-563 (D32, SD-3): a template with a version in progress (``live_version`` set) keeps
serving its live version, read from the history (setting_history.snapshot_template_version),
while the row's own columns are the working copy. Every reader of a template's content says
which copy it means: what judges get (``available_templates``, ``available_template``, what is
shared as a base, what a list's last item is kept for) is the live version; what an
administrator previews and what a Legal Text Manager's change would affect also include the
working copy. The columns are set by the lifecycle (not here); the pointer is honoured whenever
it is set, whatever the flag's state, so switching ``template_versioning`` off never shows
judges a version that is still being worked on.

DIAAT-563 (D32, T-12): the lifecycle that sets them, behind ``template_versioning``. Saving a Live
template's content, or giving it a new file, starts a version in Draft (``live_version`` is the
version judges keep, the row is the working copy) instead of reaching judges; the version moves Draft,
Test, Live (``revision_stage``) and is published, with the service lead's sign-off, by moving it to Live:
the pointer is cleared and the working copy is what judges get from then on. The template's own stage
cannot move while a version is in progress. Concurrency is the existing ``version`` token (D42): no
lock, no second approver, and no shortcut for a typo in a Live template (D32).

DIAAT-563 (D32, unit 32): Go back (``restore_template``) on a Live template, or on one with a version in
progress, puts the earlier content in the working copy as a Draft version and does not reach judges;
``discard_revision`` throws the version in progress away, putting the live version back as the working
copy as a new numbered version (history is never rewritten).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from sqlmodel import Session, func, select

from transcribe_api import setting_history
from transcribe_api.documents.content_lists import (
    TITLE,
    ContentList,
    by_id,
    content_lists,
)
from transcribe_api.documents.content_loader import WordingLock, document_content_in, get_document_content
from transcribe_api.documents.docx_blocks import read_blocks
from transcribe_api.documents.uploaded_templates import (
    LIST_TYPES,
    Box,
    BoxContent,
    FillContext,
    TemplateField,
    Value,
    asked_fields,
    box_text,
    check_template_file,
    check_values,
    dictation_sections,
    field_problem_items,
    field_problems,
    fill_template,
    find_boxes,
    link_lists,
    list_problem_items,
    list_problems,
    merge_fields,
    modernise,
    normalise_fields,
    propose_field,
)
from transcribe_api.domain.auth.permissions import ROLE_JURISDICTION_ADMIN
from transcribe_api.domain.jurisdiction_stages import STAGE_DRAFT, STAGE_LIVE, STAGE_TEST, STAGES, sees_template
from transcribe_api.domain.models_dictation import (
    LIVE_DRAFT_MAX_AGE,
    Jurisdiction,
    JurisdictionTemplate,
    LiveTranscriptDraft,
    RoleAssignment,
    SettingVersion,
)
from transcribe_api.domain.models_recording import Hearing, HearingWorkspace
from transcribe_api.jurisdictions_admin import (
    MAX_SIGN_OFF_NAME,
    AdminError,
    ConflictError,
    NotFoundError,
    NotSignedOffError,
    SignOff,
    _jurisdiction,
    set_stage,
    sign_off_record,
    version,
)
from transcribe_api.runtime.logger import logger

MAX_NAME_LENGTH = 200


class TemplateProblemsError(AdminError):
    """The fields cannot be saved yet; ``problems`` names each box or field."""

    def __init__(self, problems: list[str], *, action: str = "saved") -> None:
        self.problems = problems
        super().__init__(f"The template cannot be {action} yet. " + " ".join(problems))


class VersionInProgressError(AdminError):
    """A version of a Live template is being worked on (DIAAT-563, D32), which the request cannot go past."""


class TemplateValuesError(AdminError):
    """The values do not fit the template's fields; ``problems`` names each."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("The hearing details do not fit the template. " + " ".join(problems))


class TemplateNotDraftError(AdminError):
    """A template judges can choose (test or live) cannot be deleted (DIAAT-528): it must
    be moved back to draft first. ``stage`` is the one it is in."""

    def __init__(self, stage: str) -> None:
        self.stage = stage
        now = "currently live" if stage == STAGE_LIVE else "in test, so its test group can choose it"
        super().__init__(
            f"This template is {now} and cannot be deleted. Please change its status to Draft"
            " before attempting to delete it."
        )


def boxes_of(row: JurisdictionTemplate) -> list[Box]:
    return [Box.from_record(b) for b in row.boxes]


def fields_of(row: JurisdictionTemplate) -> list[TemplateField]:
    """The template's fields, those saved before content lists as their new types."""
    return modernise([TemplateField.model_validate(f) for f in row.fields])


def problems_of(row: JurisdictionTemplate) -> list[str]:
    return field_problems(boxes_of(row), fields_of(row))


def _name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        msg = f"The template's name must be 1 to {MAX_NAME_LENGTH} characters."
        raise AdminError(msg)
    return name


def _template(session: Session, code: str, template_id: UUID, *, lock: bool = False) -> JurisdictionTemplate:
    jurisdiction = _jurisdiction(session, code)
    query = select(JurisdictionTemplate).where(
        JurisdictionTemplate.id == template_id, JurisdictionTemplate.jurisdiction_id == jurisdiction.id
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = session.exec(query).first()
    if row is None:
        msg = f"No such template in {jurisdiction.code}"
        raise NotFoundError(msg)
    return row


def _commit(session: Session, name: str) -> None:
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        msg = f"There is already a template called “{name}” in this jurisdiction."
        raise AdminError(msg) from None


def _read_file(data: bytes) -> list[Box]:
    """The file's boxes; a file that cannot be used is refused (AdminError)."""
    from transcribe_api.documents.uploaded_templates import TemplateFileError

    try:
        check_template_file(data)
        return find_boxes(data)
    except TemplateFileError as exc:
        raise AdminError(str(exc)) from None


def _default_name(file_name: str) -> str:
    stem = file_name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if stem.lower().endswith(".docx"):
        stem = stem[:-5]
    return stem.strip()[:MAX_NAME_LENGTH] or "Template"


def _unique_name(session: Session, jurisdiction_id: UUID, name: str) -> str:
    """``name``, or with " (2)", " (3)"... when the jurisdiction has a template called it."""
    taken = set(
        session.exec(
            select(JurisdictionTemplate.name).where(JurisdictionTemplate.jurisdiction_id == jurisdiction_id)
        ).all()
    )
    unique, n = name, 2
    while unique in taken:
        suffix = f" ({n})"
        unique = f"{name[: MAX_NAME_LENGTH - len(suffix)]}{suffix}"
        n += 1
    return unique


def inspect_file(
    data: bytes, lists: list[ContentList], *, file_name: str, taken_names: set[str] | None = None
) -> dict[str, Any]:
    """What is in a Word file, for the admin to see before anything is created (DIAAT-563, S-6.10):
    its boxes, how many of each kind, a suggested name and the field each box would start with.
    A file that cannot be used is refused as an upload refuses it (AdminError, the same words).
    Reads only; nothing is stored. ``taken_names`` are the jurisdiction's template names, so the
    suggestion is one that is free."""
    boxes = _read_file(data)
    proposed = link_lists([propose_field(b, lists) for b in boxes])
    suggestion = _default_name(file_name)
    taken = taken_names or set()
    unique, n = suggestion, 2
    while unique in taken:
        suffix = f" ({n})"
        unique = f"{suggestion[: MAX_NAME_LENGTH - len(suffix)]}{suffix}"
        n += 1
    return {
        "file_name": file_name,
        "size": len(data),
        "name_suggestion": unique,
        "boxes": [{"key": b.key, "label": b.label, "kind": b.kind, "count": b.count} for b in boxes],
        "counts": {kind: sum(1 for b in boxes if b.kind == kind) for kind in ("text", "dropdown", "date")},
        "proposals": {f.tag: f.stored() for f in proposed},
    }


def inspect_upload(session: Session, code: str, file_name: str, data: bytes) -> dict[str, Any]:
    """``inspect_file`` for a jurisdiction: its content lists (read without a lock, as a list call
    does) and the names its templates already have."""
    jurisdiction = _jurisdiction(session, code)
    names = set(
        session.exec(
            select(JurisdictionTemplate.name).where(JurisdictionTemplate.jurisdiction_id == jurisdiction.id)
        ).all()
    )
    return inspect_file(data, lists_in(session, jurisdiction, lock=None), file_name=file_name, taken_names=names)


def add_template(
    session: Session,
    code: str,
    file_name: str,
    data: bytes,
    *,
    saved_by: UUID | None = None,
    name: str | None = None,
    service: str | None = None,
) -> JurisdictionTemplate:
    """A new template from an upload, with a proposed field for each box: a draft, not
    available to judges until the admin has checked its fields and moved it on.

    With ``name`` (DIAAT-563, S-6.10) the template is called that: trimmed, 1 to 200 characters,
    and refused in plain words, before anything is stored, when the jurisdiction already has a
    template called it. Without one the name comes from the file's name and is numbered when it
    is taken, as it always was. ``service`` is the service it is for (blank is none)."""
    jurisdiction = _jurisdiction(session, code)
    boxes = _read_file(data)
    if name is not None and name.strip():
        unique = _name(name)
        taken = session.exec(
            select(JurisdictionTemplate.id).where(
                JurisdictionTemplate.jurisdiction_id == jurisdiction.id, JurisdictionTemplate.name == unique
            )
        ).first()
        if taken is not None:
            msg = f"There is already a template called \u201c{unique}\u201d in this jurisdiction."
            raise AdminError(msg)
    else:
        unique = _unique_name(session, jurisdiction.id, _default_name(file_name))
    lists = lists_in(session, jurisdiction)
    row = JurisdictionTemplate(
        jurisdiction_id=jurisdiction.id,
        name=unique,
        service=(service or "").strip()[:MAX_NAME_LENGTH] or None,
        file_name=file_name[:255] or "template.docx",
        content=data,
        sha256=hashlib.sha256(data).hexdigest(),
        boxes=[b.to_record() for b in boxes],
        fields=[f.stored() for f in link_lists([propose_field(b, lists) for b in boxes])],
        stage=STAGE_DRAFT,
        enabled=False,
    )
    session.add(row)
    setting_history.record(session, row, saved_by)
    _commit(session, unique)
    session.refresh(row)
    return row


def replace_file(
    session: Session,
    code: str,
    template_id: UUID,
    file_name: str,
    data: bytes,
    expected_version: str,
    *,
    saved_by: UUID | None = None,
    versioning: bool = False,
    outcome: SaveOutcome | None = None,
) -> JurisdictionTemplate:
    """A new file for a template: fields kept for the boxes it still has; a new box
    has no field until the admin links one. Until it is complete it is a draft again,
    which judges do not see, and goes live again only with a new sign-off; and, if it
    was shared as a base, it is no longer shared until its admin shares it again. One
    started from a shared base no longer has the base's layout, so no longer says it did.

    With ``versioning`` (DIAAT-563, D32) a Live template is not changed for judges: the file goes into
    the working copy, starting a version (in Draft) when none is in progress, and the template's own stage,
    sign-off and sharing are left as they are. The new file's problems are the working copy's alone; one
    in Test goes back to Draft for them, as a template does."""
    boxes = _read_file(data)
    row = _template(session, code, template_id, lock=True)
    _check_version(row, expected_version)
    setting_history.catch_up(session, row)
    fields = merge_fields(boxes, fields_of(row))
    if row.live_version is not None or (versioning and row.stage == STAGE_LIVE):
        outcome = outcome if outcome is not None else SaveOutcome()
        if row.live_version is None:
            _start_revision(session, row)
            outcome.change = "version_started"
        else:
            outcome.change = "version_saved"
        row.file_name = file_name[:255] or row.file_name
        row.content = data
        row.sha256 = hashlib.sha256(data).hexdigest()
        row.boxes = [b.to_record() for b in boxes]
        row.fields = [f.stored() for f in fields]
        row.started_from = None
        if row.revision_stage == STAGE_TEST and field_problems(boxes, fields):
            row.revision_stage = STAGE_DRAFT
            outcome.change = outcome.change if outcome.change == "version_started" else "version_moved"
        row.updated_datetime = datetime.now(UTC)
        session.add(row)
        setting_history.record(session, row, saved_by)
        _commit(session, row.name)
        session.refresh(row)
        return row
    row.file_name = file_name[:255] or row.file_name
    row.content = data
    row.sha256 = hashlib.sha256(data).hexdigest()
    row.boxes = [b.to_record() for b in boxes]
    row.fields = [f.stored() for f in fields]
    row.started_from = None
    if field_problems(boxes, fields):
        _move(row, STAGE_DRAFT, None)
        row.shared_as_base = False
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by)
    _commit(session, row.name)
    session.refresh(row)
    return row


def _check_version(row: JurisdictionTemplate, expected_version: str) -> None:
    if version(row) != expected_version:  # type: ignore[arg-type]
        msg = "The template was changed meanwhile. Reload it and make your change again."
        raise ConflictError(msg)


def _move(row: JurisdictionTemplate, stage: str, sign_off: SignOff | None) -> None:
    set_stage(row, stage, sign_off)
    # For the previous release's pods while this one rolls out: they read ``enabled``.
    # What they write to it is kept to the stage rules by the database (0012).
    row.enabled = row.stage == STAGE_LIVE


@dataclass
class SaveOutcome:
    """What a save did about versions, for the audit record (DIAAT-563, D40): ``change`` is
    ``version_started`` (the save began a new version), ``version_published``, ``version_moved`` (to
    another stage) or ``version_saved`` (more work on the version in progress), None when the save
    did nothing about versions. ``previous_live`` is the live version a publish replaced."""

    change: str | None = None
    previous_live: int | None = None


def _start_revision(session: Session, row: JurisdictionTemplate) -> None:
    """Begin a version of a Live template: the version judges keep is the latest one, as it is after
    ``catch_up`` (it is the row as it is now) and before this save's own, which is the working copy."""
    latest = setting_history.latest_number(session, row)
    if latest is None:  # catch_up has recorded the row, so this is a broken history, not a request to refuse
        msg = f"Template {row.id} has no saved version to keep live"
        raise RuntimeError(msg)
    row.live_version = latest
    row.revision_stage = STAGE_DRAFT


def _in_progress_error(session: Session, row: JurisdictionTemplate) -> VersionInProgressError:
    number = setting_history.latest_number(session, row)
    return VersionInProgressError(f"Discard version {number} or publish it first.")


def _sign_off_version(row: JurisdictionTemplate, sign_off: SignOff | None) -> None:
    """The service lead's sign-off for the version being published: a typed name, recorded with
    who recorded it and when, replacing the one the live version went live with."""
    name = " ".join((sign_off.service_lead if sign_off else "").split())
    if not name:
        raise NotSignedOffError
    row.signed_off_by = name[:MAX_SIGN_OFF_NAME]
    row.signed_off_at = datetime.now(UTC)
    row.signed_off_recorded_by = sign_off.recorded_by if sign_off else None


def _save_revision(
    session: Session,
    row: JurisdictionTemplate,
    *,
    name: str,
    service: str | None,
    fields: list[TemplateField],
    lists: list[ContentList],
    revision_stage: str | None,
    sign_off: SignOff | None,
    shared_as_base: bool | None,
    saved_by: UUID | None,
    outcome: SaveOutcome,
) -> JurisdictionTemplate:
    """A save of a Live template (DIAAT-563, D32): the row's own columns are the working copy, so what
    judges get does not change. It starts a version (in Draft) when none is in progress, saves the work
    on it, and moves it when ``revision_stage`` says so: Draft or Test as unit 5 does (Test is refused
    with every problem, nothing saved), Live publishes it with ``sign_off``. ``row`` is locked and
    ``catch_up`` has run. A Draft version may carry problems; the Live template's stage does not move."""
    new_name = _name(name)
    new_service = (service or "").strip()[:MAX_NAME_LENGTH] or None
    stored = [f.stored() for f in fields]
    starting = row.live_version is None
    # Against the fields as the editor shows them (modernised): a row saved before content lists never
    # equals what the web sends back, which would make an unchanged save look like new work.
    changed = (new_name, new_service, stored) != (row.name, row.service, [f.stored() for f in fields_of(row)])
    if starting and not changed:
        # Nothing to put in a version: there is none to move, and only what is not versioned (sharing) can be saved.
        if revision_stage is not None:
            msg = "There is no version in progress to move."
            raise AdminError(msg)
        if shared_as_base is not None:
            row.shared_as_base = shared_as_base
            row.updated_datetime = datetime.now(UTC)
            session.add(row)
            _commit(session, row.name)
            session.refresh(row)
        return row
    target = revision_stage or (STAGE_DRAFT if starting else row.revision_stage) or STAGE_DRAFT
    if target != STAGE_DRAFT:
        problems = field_problems(boxes_of(row), fields) + list_problems(fields, lists, judges_choose=True)
        if problems:
            raise TemplateProblemsError(problems)
    if target == STAGE_LIVE:
        _sign_off_version(row, sign_off)  # before anything is changed
    if starting:
        _start_revision(session, row)
        outcome.change = "version_started"
    elif changed:
        outcome.change = "version_saved"
    row.name, row.service, row.fields = new_name, new_service, stored
    if target == STAGE_LIVE:
        outcome.previous_live = row.live_version
        row.live_version = None
        row.revision_stage = None
        outcome.change = "version_published"
    else:
        if target != row.revision_stage:
            outcome.change = outcome.change or "version_moved"
        row.revision_stage = target
    if shared_as_base is not None:
        row.shared_as_base = shared_as_base
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by)
    _commit(session, row.name)
    session.refresh(row)
    return row


def update_template(
    session: Session,
    code: str,
    template_id: UUID,
    *,
    name: str,
    service: str | None,
    fields: list[TemplateField],
    stage: str,
    expected_version: str,
    sign_off: SignOff | None = None,
    shared_as_base: bool | None = None,
    saved_by: UUID | None = None,
    draft_with_problems: bool = False,
    revision_stage: str | None = None,
    versioning: bool = False,
    outcome: SaveOutcome | None = None,
) -> JurisdictionTemplate:
    """Save the admin's fields and who can choose it (``stage``): every box linked and
    every field complete, or nothing is saved (TemplateProblemsError names what is
    missing). It goes live only with ``sign_off`` (NotSignedOffError). ``shared_as_base``
    shares it with other jurisdictions or stops sharing it (DIAAT-336); None leaves it
    as it is.

    With ``draft_with_problems`` (``templates_redesign``, DIAAT-563, S-6.9) a save whose ``stage`` is
    Draft is stored whatever the problems of its boxes and fields, so work can be kept before every
    box is complete; the problems stay on the record and judges are not offered a template that has
    any (``available_templates``). Test and Live are refused with the problems, saving nothing, as
    without it, so a Live template is never moved to Draft silently: only a save that asks for
    Draft carries problems. Fields that cannot be stored at all are refused before this is reached.

    With ``versioning`` (``template_versioning`` and ``templates_redesign``, DIAAT-563, D32) a save of a
    Live template that keeps it Live (``stage`` live) is a save of a version in progress: it starts one
    (``_save_revision``) and judges keep the live version. ``revision_stage`` then moves that version
    (draft, test or live, which publishes it with ``sign_off``). While a version is in progress the
    template's own ``stage`` cannot differ from the one it has (VersionInProgressError); the same stage is
    accepted, as the editor always sends it. ``outcome`` says what was done about versions."""
    row = _template(session, code, template_id, lock=True)
    _check_version(row, expected_version)
    setting_history.catch_up(session, row)
    fields = normalise_fields(fields)
    lists = lists_in(session, _jurisdiction(session, code))
    outcome = outcome if outcome is not None else SaveOutcome()
    if row.live_version is not None and stage != row.stage:
        raise _in_progress_error(session, row)
    if row.live_version is not None and revision_stage is not None and not versioning:
        msg = "Template versions are switched off: discard the version in progress instead."
        raise AdminError(msg)
    if row.live_version is not None or (versioning and row.stage == STAGE_LIVE and stage == STAGE_LIVE):
        return _save_revision(
            session,
            row,
            name=name,
            service=service,
            fields=fields,
            lists=lists,
            revision_stage=revision_stage,
            sign_off=sign_off,
            shared_as_base=shared_as_base,
            saved_by=saved_by,
            outcome=outcome,
        )
    if versioning and revision_stage is not None:
        msg = "There is no version in progress to move."
        raise AdminError(msg)
    problems = field_problems(boxes_of(row), fields) + list_problems(fields, lists, judges_choose=stage != STAGE_DRAFT)
    if problems and not (draft_with_problems and stage == STAGE_DRAFT):
        raise TemplateProblemsError(problems)
    row.name = _name(name)
    row.service = (service or "").strip()[:MAX_NAME_LENGTH] or None
    row.fields = [f.stored() for f in fields]
    if stage not in STAGES:
        msg = f"The stage must be one of {', '.join(STAGES)}"
        raise AdminError(msg)
    _move(row, stage, sign_off)
    if shared_as_base is not None:
        row.shared_as_base = shared_as_base
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by)
    _commit(session, row.name)
    session.refresh(row)
    return row


def restore_template(
    session: Session,
    code: str,
    template_id: UUID,
    number: int,
    *,
    expected_version: str,
    saved_by: UUID | None = None,
    versioning: bool = False,
    outcome: SaveOutcome | None = None,
) -> JurisdictionTemplate:
    """Go back to version ``number`` (DIAAT-348): its name, file and fields saved again,
    as a new version. Who can choose the template (its stage and sign-off) stays as it is
    now, so judges get the earlier version from then on. One past draft must still have
    every box linked (TemplateProblemsError).

    With ``versioning`` (DIAAT-563, D32) a Live template is not changed for judges: the content goes
    into the working copy, starting a version in Draft when none is in progress, as a save does. With a
    version in progress (whatever the flag says, as for a save) it replaces the working copy and puts
    the version back to Draft. The working copy may carry problems, as a Draft does; the template's own
    stage, sign-off and sharing stay as they are. ``outcome`` says what was done about versions."""
    row = _template(session, code, template_id, lock=True)
    _check_version(row, expected_version)
    earlier = setting_history.version_of(session, setting_history.KIND_TEMPLATE, row.id, number)
    if earlier is None:
        msg = f"The template has no version {number}"
        raise NotFoundError(msg)
    snapshot = earlier.snapshot
    content = row.content if snapshot["sha256"] == row.sha256 else setting_history.file_of(session, snapshot["sha256"])
    if content is None:
        msg = f"The file of version {number} is not kept"
        raise NotFoundError(msg)
    boxes = [Box.from_record(b) for b in snapshot["boxes"]]
    try:
        fields = [TemplateField.model_validate(f) for f in snapshot["fields"]]
    except ValueError as exc:
        msg = f"Version {number} cannot be put back: {exc}"
        raise AdminError(msg) from None
    revising = row.live_version is not None or (versioning and row.stage == STAGE_LIVE)
    if not revising:
        problems = field_problems(boxes, fields) + list_problems(
            fields, lists_in(session, _jurisdiction(session, code)), judges_choose=row.stage != STAGE_DRAFT
        )
        if problems and row.stage != STAGE_DRAFT:
            raise TemplateProblemsError(problems)
    setting_history.catch_up(session, row)
    if revising:
        outcome = outcome if outcome is not None else SaveOutcome()
        if row.live_version is None:
            _start_revision(session, row)
            outcome.change = "version_started"
        else:
            outcome.change = "version_moved" if row.revision_stage not in (None, STAGE_DRAFT) else "version_saved"
        row.revision_stage = STAGE_DRAFT
    row.name = _name(snapshot["name"])
    row.service = snapshot.get("service")
    row.file_name = snapshot["file_name"]
    row.content = content
    row.sha256 = snapshot["sha256"]
    row.boxes = snapshot["boxes"]
    row.fields = snapshot["fields"]
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by, restored_from=number)
    _commit(session, row.name)
    session.refresh(row)
    return row


def discard_revision(
    session: Session,
    code: str,
    template_id: UUID,
    *,
    expected_version: str,
    saved_by: UUID | None = None,
) -> tuple[JurisdictionTemplate, int]:
    """Throw away the version in progress (DIAAT-563, D32): the live version's name, service, file and
    fields are put back as the working copy, as a new numbered version (the history is not rewritten),
    and the pointer and the version's stage are cleared. What judges get, the template's stage, its
    sign-off and its sharing are untouched. With no version in progress nothing is changed
    (ConflictError, 409). Honoured whatever the flags say, so a version can be discarded after
    ``template_versioning`` is switched off. Returns the row and the live version's number."""
    row = _template(session, code, template_id, lock=True)
    _check_version(row, expected_version)
    live_number = row.live_version
    if live_number is None:
        msg = "There is no version in progress to discard."
        raise ConflictError(msg)
    setting_history.catch_up(session, row)
    live = setting_history.version_of(session, setting_history.KIND_TEMPLATE, row.id, live_number)
    snapshot = live.snapshot if live is not None else None
    content = None
    if snapshot is not None:
        content = (
            row.content if snapshot["sha256"] == row.sha256 else setting_history.file_of(session, snapshot["sha256"])
        )
    if snapshot is None or content is None:
        msg = f"The live version {live_number} is not kept, so the version in progress cannot be discarded"
        raise NotFoundError(msg)
    row.name = snapshot["name"]
    row.service = snapshot.get("service")
    row.file_name = snapshot["file_name"]
    row.content = content
    row.sha256 = snapshot["sha256"]
    row.boxes = snapshot["boxes"]
    row.fields = snapshot["fields"]
    row.live_version = None
    row.revision_stage = None
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by, restored_from=live_number)
    _commit(session, row.name)
    session.refresh(row)
    return row, live_number


class Stored(NamedTuple):
    """A version of a template as it is stored (name, file, boxes and fields), read for a copy:
    the row itself, or its live version from the history while a new one is being worked on."""

    id: UUID
    name: str
    service: str | None
    file_name: str
    sha256: str
    boxes: list[dict[str, Any]]
    fields: list[dict[str, Any]]
    content: bytes | None = None


def stored_problems(boxes: list[dict[str, Any]], fields: list[dict[str, Any]]) -> list[str]:
    """``problems_of`` for stored boxes and fields. A version whose fields cannot be read has
    a problem: it is not shared."""
    try:
        return field_problems(
            [Box.from_record(b) for b in boxes], modernise([TemplateField.model_validate(f) for f in fields])
        )
    except ValueError as exc:
        return [f"Its fields cannot be read: {exc}"]


def _live_stored(session: Session, row: JurisdictionTemplate, *, with_file: bool = False) -> Stored | None:
    """What judges get of the row, as stored: the row itself, or its live version while a new one is
    being worked on. None when the live version cannot be found (or, with ``with_file``, its file),
    so nothing is shared or copied from a damaged history."""
    if row.live_version is None:
        return Stored(
            row.id,
            row.name,
            row.service,
            row.file_name,
            row.sha256,
            row.boxes,
            row.fields,
            row.content if with_file else None,
        )
    found = setting_history.version_of(session, setting_history.KIND_TEMPLATE, row.id, row.live_version)
    if found is None:
        return None
    snapshot = found.snapshot
    content = setting_history.file_of(session, snapshot["sha256"]) if with_file else None
    if with_file and content is None:
        return None
    return Stored(
        row.id,
        snapshot["name"],
        snapshot.get("service"),
        snapshot["file_name"],
        snapshot["sha256"],
        snapshot["boxes"],
        snapshot["fields"],
        content,
    )


def shared_templates(session: Session) -> list[tuple[Stored, Jurisdiction]]:
    """The templates shared as a base (DIAAT-336), each with its jurisdiction: complete
    ones only, so a copy starts from one that works. While a template has a version in progress
    its live version is what is offered (DIAAT-563): another jurisdiction never copies untested
    content."""
    rows = session.exec(
        select(JurisdictionTemplate, Jurisdiction)
        .join(Jurisdiction, Jurisdiction.id == JurisdictionTemplate.jurisdiction_id)  # type: ignore[arg-type]
        .where(JurisdictionTemplate.shared_as_base)
        .order_by(JurisdictionTemplate.name, Jurisdiction.code)
        # Listed by name: the files are not read.
        .options(defer(JurisdictionTemplate.content))  # type: ignore[arg-type]
    ).all()
    offered = [(_live_stored(session, row), jurisdiction) for row, jurisdiction in rows]
    return [
        (stored, jurisdiction)
        for stored, jurisdiction in offered
        if stored is not None and not stored_problems(stored.boxes, stored.fields)
    ]


def shared_template_record(row: Stored, jurisdiction: Jurisdiction) -> dict[str, Any]:
    """What an admin chooses a base by."""
    return {
        "id": str(row.id),
        "name": row.name,
        "service": row.service,
        "jurisdiction": jurisdiction.code,
        "jurisdiction_name": jurisdiction.display_name or jurisdiction.name,
        "field_count": len(row.fields),
    }


def add_from_base(session: Session, code: str, base_id: UUID, *, saved_by: UUID | None = None) -> JurisdictionTemplate:
    """A new template of the jurisdiction from a copy of a shared one (DIAAT-336): its
    file, boxes, name and fields, as they are now. A draft, as an upload is, for the
    admin to change and move on; later changes to the shared one do not change it."""
    jurisdiction = _jurisdiction(session, code)
    shared = session.exec(
        select(JurisdictionTemplate, Jurisdiction)
        .join(Jurisdiction, Jurisdiction.id == JurisdictionTemplate.jurisdiction_id)  # type: ignore[arg-type]
        .where(JurisdictionTemplate.id == base_id, JurisdictionTemplate.shared_as_base)
    ).first()
    if shared is None:
        msg = "That template is no longer shared as a base."
        raise NotFoundError(msg)
    shared_row, home = shared
    # The live version while a new one is in progress (DIAAT-563): never untested content.
    base = _live_stored(session, shared_row, with_file=True)
    if base is None:
        msg = "That template is no longer shared as a base."
        raise NotFoundError(msg)
    problems = stored_problems(base.boxes, base.fields)
    if problems:
        raise TemplateProblemsError(problems, action="copied")
    assert base.content is not None
    unique = _unique_name(session, jurisdiction.id, base.name)
    row = JurisdictionTemplate(
        jurisdiction_id=jurisdiction.id,
        name=unique,
        file_name=base.file_name,
        content=base.content,
        sha256=base.sha256,
        boxes=base.boxes,
        fields=[
            f.stored()
            for f in _with_own_lists(
                modernise([TemplateField.model_validate(f) for f in base.fields]),
                lists_in(session, home, lock=None),
                lists_in(session, jurisdiction),
            )
        ],
        stage=STAGE_DRAFT,
        enabled=False,
        started_from={
            "template_id": str(base.id),
            "name": base.name,
            "jurisdiction": home.code,
            "jurisdiction_name": home.display_name or home.name,
            "copied_at": datetime.now(UTC).isoformat(),
        },
    )
    session.add(row)
    setting_history.record(session, row, saved_by)
    _commit(session, unique)
    session.refresh(row)
    return row


def _with_own_lists(
    fields: list[TemplateField], theirs: list[ContentList], ours: list[ContentList]
) -> list[TemplateField]:
    """A copied template's fields, choosing from the jurisdiction's own lists: nothing is
    shared, so each list the base chose from is the copy's list of the same name, each
    part printed its part of the same name, and each item a paragraph depends on its item
    of the same title. One with no such list keeps the base's, and the admin is asked to
    choose one of their own before it can be saved (list_problems)."""
    own_by_name = {lst.name.casefold(): lst for lst in ours}
    pairs = {lst.id: (lst, own_by_name[lst.name.casefold()]) for lst in theirs if lst.name.casefold() in own_by_name}

    def same_name(found: Any, among: tuple[Any, ...] | list[Any], attribute: str) -> str | None:
        name = getattr(found, attribute).casefold() if found else None
        return next((x.id for x in among if getattr(x, attribute).casefold() == name), None)

    def own_part(pair: tuple[ContentList, ContentList], part: str | None) -> str | None:
        if not part or part == "title":
            return part
        return same_name(pair[0].part(part), pair[1].parts, "name") or part

    pair_of = {f.tag: pairs[f.content_list] for f in fields if f.type in LIST_TYPES and f.content_list in pairs}
    copied = []
    for f in fields:
        pair = pair_of.get(f.tag) or (pair_of.get(f.question or "") if f.type == "from_list" else None)
        update: dict[str, Any] = {}
        if pair is not None:
            update = {"part": own_part(pair, f.part), "heading": own_part(pair, f.heading)}
            if f.content_list:
                update["content_list"] = pair[1].id
        if f.rules:
            rules = []
            for rule in f.rules:
                rule_pair = pair_of.get(rule.field)
                if rule_pair is not None and rule.answer:
                    answer = same_name(rule_pair[0].item(rule.answer), rule_pair[1].items, "title")
                    rule = rule.model_copy(update={"answer": answer or rule.answer})
                rules.append(rule)
            update["rules"] = rules
        copied.append(f.model_copy(update=update) if update else f)
    return copied


class DeletedTemplate(NamedTuple):
    """What a delete removed: the name, the stage it was in, and its last saved version number."""

    name: str
    stage: str
    version: int | None


def delete_template(session: Session, code: str, template_id: UUID) -> DeletedTemplate:
    """Delete a template. Its history is kept, with it as it was last (catch_up), so a
    judge's draft started with it can still be finished (DIAAT-339).

    Only a draft (DIAAT-528, DIAAT-563): one judges can choose, live or in test, is refused
    (TemplateNotDraftError) until it is moved back to draft, checked under the row's lock so a change of
    stage meanwhile is seen. One with a version in progress is refused first (VersionInProgressError):
    discard the version, then move it to Draft."""
    row = _template(session, code, template_id, lock=True)
    name, stage = row.name, row.stage
    if row.live_version is not None:  # DIAAT-563, D32: a version in progress comes first
        msg = (
            f"\u201c{name}\u201d has a version in progress. "
            "Discard it, then move the template to Draft, then delete it."
        )
        raise VersionInProgressError(msg)
    if stage != STAGE_DRAFT:
        raise TemplateNotDraftError(stage)
    setting_history.catch_up(session, row)
    version_number = setting_history.latest_number(session, row)
    session.delete(row)
    session.commit()
    return DeletedTemplate(name, stage, version_number)


def templates_of(session: Session, code: str) -> list[JurisdictionTemplate]:
    jurisdiction = _jurisdiction(session, code)
    return list(
        session.exec(
            select(JurisdictionTemplate)
            .where(JurisdictionTemplate.jurisdiction_id == jurisdiction.id)
            .order_by(JurisdictionTemplate.name)
        ).all()
    )


def lists_for_records(session: Session, code: str) -> list[ContentList]:
    """The jurisdiction's content lists for the admin area's records (template_record):
    read once for every record of a call, and without the share lock a save takes, since
    listing is a read and must not hold up the Legal Text Manager."""
    return lists_in(session, _jurisdiction(session, code), lock=None)


def _iso_utc(stamp: datetime | None) -> str | None:
    if stamp is None:
        return None
    return (stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)).isoformat()


def proposals_for(row: JurisdictionTemplate, fields: list[TemplateField], lists: list[ContentList]) -> dict[str, Any]:
    """A starting field for each box the template has no field for (after a new file), as
    an upload proposes it, by box key. Linked with the template's own questions, so a
    From a list box finds the question it prints the answers of. Empty when every box has one."""
    linked = {f.tag for f in fields}
    unlinked = [b for b in boxes_of(row) if b.key not in linked]
    if not unlinked:
        return {}
    proposed = {f.tag: f for f in link_lists([*fields, *(propose_field(b, lists) for b in unlinked)])}
    return {b.key: proposed[b.key].stored() for b in unlinked}


def latest_numbers(session: Session, template_ids: list[UUID]) -> dict[UUID, int]:
    """The number of each template's latest saved version, for all of them in one query
    (a template with no saved version is not in it)."""
    if not template_ids:
        return {}
    return dict(
        session.exec(
            select(SettingVersion.object_id, func.max(SettingVersion.number))
            .where(SettingVersion.kind == setting_history.KIND_TEMPLATE, SettingVersion.object_id.in_(template_ids))  # type: ignore[attr-defined]
            .group_by(SettingVersion.object_id)
        ).all()
    )


def records_of(session: Session, code: str, rows: list[JurisdictionTemplate]) -> list[dict[str, Any]]:
    """template_record for each of ``rows`` of ``code``: the content lists and the latest version
    numbers are read once for all of them."""
    lists = lists_for_records(session, code)
    numbers = latest_numbers(session, [row.id for row in rows])
    return [template_record(row, lists, version_number=numbers.get(row.id)) for row in rows]


def template_record(
    row: JurisdictionTemplate, lists: list[ContentList], *, version_number: int | None = None
) -> dict[str, Any]:
    """The admin area's view of a template: everything but the file itself. ``lists`` are
    the jurisdiction's content lists (lists_for_records): its problems include those a
    save would also refuse for them.

    DIAAT-563: ``version_number`` is the number of its latest saved version (records_of reads it
    for a list in one query), the version the row's own columns are. ``live_version`` is the one
    judges get while a new version is being worked on and ``revision_stage`` that version's
    stage (both None when none is); ``live_stage`` is the stage of the live version (``stage``
    and the sign-off always are). The rest is the row's own columns, the working copy while a
    version is in progress."""
    fields = fields_of(row)
    field_items = field_problem_items(boxes_of(row), fields)
    items = [
        *field_items,
        *list_problem_items(fields, lists, judges_choose=row.stage != STAGE_DRAFT),
    ]
    return {
        "id": str(row.id),
        "name": row.name,
        "service": row.service,
        "file_name": row.file_name,
        "stage": row.stage,
        "sign_off": sign_off_record(row),
        # Live; what the previous web release shows (DIAAT-344).
        "enabled": row.stage == STAGE_LIVE,
        "boxes": row.boxes,
        # As the types that replace the legacy ones, so the editor meets only the 11.
        # Storage is unchanged until the next save.
        "fields": [f.stored() for f in fields],
        # Field problems only: what the previous web release shows.
        "problems": [item.message for item in field_items],
        # Every problem a save would refuse, each with the setting that fixes it.
        "problem_items": [{"tag": i.tag, "setting": i.setting, "index": i.index, "message": i.message} for i in items],
        "proposals": proposals_for(row, fields, lists),
        "version": version(row),  # type: ignore[arg-type]
        "updated_at": _iso_utc(row.updated_datetime),
        # DIAAT-336.
        "shared_as_base": row.shared_as_base,
        "started_from": row.started_from,
        # DIAAT-563 (D32).
        "version_number": version_number,
        "live_version": row.live_version,
        "revision_stage": row.revision_stage,
        "live_stage": row.stage if row.live_version is not None else None,
    }


def record_of(session: Session, code: str, row: JurisdictionTemplate) -> dict[str, Any]:
    """template_record for one row of ``code``, reading the jurisdiction's content lists."""
    return template_record(
        row, lists_for_records(session, code), version_number=setting_history.latest_number(session, row)
    )


def in_test_group(session: Session, user_id: UUID, jurisdiction_id: UUID) -> bool:
    """Whether the user is in the jurisdiction's test group (DIAAT-347): one of their
    assignments there is marked tester, or they are its administrator. Whatever role
    they work as now: an administrator also works there as a Judge (DIAAT-373)."""
    rows = session.exec(
        select(RoleAssignment.role, RoleAssignment.tester).where(
            RoleAssignment.user_id == user_id, RoleAssignment.jurisdiction_id == jurisdiction_id
        )
    ).all()
    return any(tester or role == ROLE_JURISDICTION_ADMIN for role, tester in rows)


def _offered_to(row: JurisdictionTemplate, testing: bool) -> str:
    """Which copy of the row a user is offered (DIAAT-563): ``"working"`` (the row itself: the
    version in progress, for the test group while it is in Test), ``"live"`` (the row's live version,
    from the history) or ``""`` (none). With no version in progress the row is the only copy."""
    if row.stage == STAGE_DRAFT:
        return ""
    if row.live_version is None:
        return "working" if sees_template(row.stage, testing) else ""
    if testing and row.revision_stage == STAGE_TEST:
        return "working"
    return "live" if sees_template(row.stage, testing) else ""


def _served(
    session: Session, row: JurisdictionTemplate, testing: bool, *, with_file: bool = True
) -> TemplateVersion | None:
    """The version of the row the user gets, if any: complete, checked on the copy served and not on
    the working copy (an incomplete working copy must not hide the live version from judges). A tester
    whose working copy in Test is incomplete gets the live version instead."""
    offered = _offered_to(row, testing)
    if offered == "working" and not problems_of(row):
        # Stored stage of the copy served: the row's own, or Test for the version in progress.
        return replace(TemplateVersion.of(row), stage=row.stage if row.live_version is None else STAGE_TEST)
    if row.live_version is None or not sees_template(row.stage, testing):
        return None
    live = setting_history.snapshot_template_version(session, row, row.live_version, with_file=with_file)
    # The live version of a template is Live (a Draft is never reached here: sees_template).
    return replace(live, stage=row.stage) if live is not None else None


def _tested(row: JurisdictionTemplate) -> bool:
    """Whether a version of the row is in Test, which only the test group is offered."""
    return row.stage == STAGE_TEST or (row.live_version is not None and row.revision_stage == STAGE_TEST)


def available_templates(session: Session, jurisdiction_id: UUID, user_id: UUID) -> list[TemplateVersion]:
    """What the user can choose in the jurisdiction (DIAAT-347): live ones, and those in
    test when they are in its test group, with every box linked. With a version in
    progress (DIAAT-563) a judge gets the live version, a tester the one in Test; the
    versions are complete as they are served, whatever the other copy is."""
    rows = session.exec(
        select(JurisdictionTemplate)
        .where(JurisdictionTemplate.jurisdiction_id == jurisdiction_id, JurisdictionTemplate.stage != STAGE_DRAFT)
        .order_by(JurisdictionTemplate.name)
    ).all()
    testing = any(_tested(row) for row in rows) and in_test_group(session, user_id, jurisdiction_id)
    served = (_served(session, row, testing, with_file=False) for row in rows)
    return [version for version in served if version is not None]


def available_template(
    session: Session, jurisdiction_id: UUID, template_id: UUID, user_id: UUID
) -> TemplateVersion | None:
    """The version of one template the user can choose now (``available_templates``), with its file."""
    row = session.exec(
        select(JurisdictionTemplate).where(
            JurisdictionTemplate.id == template_id,
            JurisdictionTemplate.jurisdiction_id == jurisdiction_id,
        )
    ).first()
    if row is None:
        return None
    testing = _tested(row) and in_test_group(session, user_id, jurisdiction_id)
    return _served(session, row, testing)


def judge_fields(fields: list[TemplateField]) -> list[TemplateField]:
    """The fields a judge fills, in the admin's order: the questions, and each Same as
    another box box that repeats one (asked_copy)."""
    return asked_fields(fields)


# A version of a template as a judge's draft started with it (DIAAT-339) ------------------


def revision_of(sha256: str, fields: list[dict[str, Any]]) -> str:
    """What a template fills a document from, in short: its file and its fields. The
    same for a version whose name, stage or sign-off alone changed."""
    content = json.dumps({"sha256": sha256, "fields": fields}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()[:32]


@dataclass
class TemplateVersion:
    """A template as it is now or as it was: what a judge's form and document are made from."""

    id: UUID
    name: str
    service: str | None
    sha256: str
    fields: list[TemplateField]
    revision: str
    content: bytes | None = None
    # The stored stage this copy is at, "live" or "test", when known (what the judge's New hearing
    # page labels a template in Test by); never a Draft, which is offered to no judge. Set where a
    # copy is served (``_served``), from the row, not from a request.
    stage: str | None = None

    @classmethod
    def of(cls, row: JurisdictionTemplate) -> TemplateVersion:
        return cls(
            id=row.id,
            name=row.name,
            service=row.service,
            sha256=row.sha256,
            fields=fields_of(row),
            revision=revision_of(row.sha256, row.fields),
            content=row.content,
        )


def template_version(
    session: Session, jurisdiction_id: UUID, template_id: UUID, user_id: UUID, revision: str | None
) -> TemplateVersion | None:
    """The template a judge's work is made from: as it is now and only while they can
    choose it, with no ``revision`` (a page from before DIAAT-339); else the version
    ``revision`` names, as its draft started with it. That is the one now while they can
    choose it, else an earlier one from the history: kept once the template has changed
    or been switched off, so long as they could choose that version then (live, or in
    test while they are in its test group) and it was complete. None when there is none
    they may use. The file is read with it.

    DIAAT-563: a snapshot of a working copy carries the stage of that version, so one made while
    a version was in Draft is served to no one by this lookup, and one in Test to the test group
    only; a version that was live is served as before."""
    current = available_template(session, jurisdiction_id, template_id, user_id)
    if current is not None and (revision is None or current.revision == revision):
        return current
    if revision is None:
        return None
    versions = session.exec(
        select(SettingVersion)
        .where(
            SettingVersion.kind == setting_history.KIND_TEMPLATE,
            SettingVersion.object_id == template_id,
            SettingVersion.jurisdiction_id == jurisdiction_id,
        )
        .order_by(SettingVersion.number.desc())  # type: ignore[attr-defined]
    ).all()
    matching = [v.snapshot for v in versions if revision_of(v.snapshot["sha256"], v.snapshot["fields"]) == revision]
    testing: bool | None = None
    for snapshot in matching:
        stage = snapshot.get("stage")
        if stage == STAGE_TEST and testing is None:
            testing = in_test_group(session, user_id, jurisdiction_id)
        if not sees_template(stage, bool(testing)):
            continue
        # Every match has the same file and fields: one that cannot be used, none can.
        found = setting_history.version_from_snapshot(session, template_id, snapshot, revision=revision)
        if found is not None and stage in (STAGE_LIVE, STAGE_TEST):
            found = replace(found, stage=stage)
        return found
    return None


def template_version_number(session: Session, jurisdiction_id: UUID, template_id: UUID, revision: str) -> int | None:
    """The number of the newest saved version of the template whose content is ``revision`` (a later save that changed
    only a name or stage has the same revision, DIAAT-339), as the history shows it; None when no saved version has it
    (a template never saved since versions began). "Built from <name> (version n)" on the decision (DIAAT-539)."""
    versions = session.exec(
        select(SettingVersion)
        .where(
            SettingVersion.kind == setting_history.KIND_TEMPLATE,
            SettingVersion.object_id == template_id,
            SettingVersion.jurisdiction_id == jurisdiction_id,
        )
        .order_by(SettingVersion.number.desc())  # type: ignore[attr-defined]
    ).all()
    for saved in versions:
        if revision_of(saved.snapshot["sha256"], saved.snapshot["fields"]) == revision:
            return saved.number
    return None


# Filling a template: a judge's submission and the admin's preview (DIAAT-346) -----------


def jurisdiction_lists(jurisdiction_id: UUID) -> list[ContentList]:
    """The jurisdiction's content lists, as its Legal Text Manager keeps them now."""
    return content_lists(get_document_content(jurisdiction_id))


def lists_of(jurisdiction: Jurisdiction) -> list[ContentList]:
    return jurisdiction_lists(jurisdiction.id)


def lists_in(session: Session, jurisdiction: Jurisdiction, *, lock: WordingLock | None = "share") -> list[ContentList]:
    """The jurisdiction's content lists, read in ``session``'s transaction: for a template
    save, which checks or proposes its fields from them, shared until it commits, so no
    list change takes away what it found (content_loader.document_content_in)."""
    return content_lists(document_content_in(session, jurisdiction.id, lock=lock))


def _requires_from(fields: list[TemplateField], list_id: str) -> list[TemplateField]:
    """The required questions choosing from the list ``list_id``."""
    return [f for f in fields if f.type in LIST_TYPES and f.content_list == list_id and f.required]


@dataclass(frozen=True)
class FrameworksNeeded:
    """What keeps a list's last item a judge can choose (DIAAT-415: the last legal
    framework), by template name: templates judges can choose, and templates of unfinished
    decisions (a draft keeps the version it started with, DIAAT-339), whose required
    question chooses from it."""

    templates: list[str]
    drafts: list[str]

    def __bool__(self) -> bool:
        return bool(self.templates or self.drafts)


def _live_content(session: Session, row: JurisdictionTemplate) -> tuple[str, list[TemplateField]]:
    """The name and fields of what judges get of the row: the row itself, or its live version from
    the history while a new one is being worked on (DIAAT-563). A live version that cannot be read
    falls back to the row's own, which keeps more lists in use, not fewer."""
    if row.live_version is not None:
        found = setting_history.version_of(session, setting_history.KIND_TEMPLATE, row.id, row.live_version)
        if found is not None:
            try:
                return found.snapshot["name"], modernise(
                    [TemplateField.model_validate(f) for f in found.snapshot["fields"]]
                )
            except ValueError:
                pass
    return row.name, fields_of(row)


def frameworks_needed(session: Session, jurisdiction_id: UUID, list_id: str) -> FrameworksNeeded:
    """What keeps the list's last item. A template with a version in progress (DIAAT-563) counts
    by its live version, which judges choose, and by its working copy while that is in Test (the
    test group chooses it): not by a working copy in Draft, so a list the live version uses cannot
    be emptied because the working copy dropped it."""
    rows = _templates_without_files(session, jurisdiction_id)
    templates: list[str] = []
    for row in rows:
        if row.stage == STAGE_DRAFT:
            continue
        name, fields = _live_content(session, row)
        if _requires_from(fields, list_id):
            templates.append(name)
        in_test = row.live_version is not None and row.revision_stage == STAGE_TEST
        if in_test and _requires_from(fields_of(row), list_id):
            templates.append(row.name)
    return FrameworksNeeded(templates=templates, drafts=_drafts_needing(session, jurisdiction_id, rows, list_id))


def _templates_without_files(session: Session, jurisdiction_id: UUID) -> list[JurisdictionTemplate]:
    return list(
        session.exec(
            select(JurisdictionTemplate)
            .options(defer(JurisdictionTemplate.content))  # type: ignore[arg-type]
            .where(JurisdictionTemplate.jurisdiction_id == jurisdiction_id)
            .order_by(JurisdictionTemplate.name)
        ).all()
    )


def _live_forms(session: Session, jurisdiction_id: UUID) -> list[dict[str, Any]]:
    """The form (hearing details, and the template part) of each unfinished decision in
    the jurisdiction: each unexpired live draft, and each hearing's workspace (DIAAT-554, D30)."""
    forms = [
        draft.form_data
        for draft in session.exec(
            select(LiveTranscriptDraft)
            .options(defer(LiveTranscriptDraft.transcript))  # type: ignore[arg-type]
            .where(LiveTranscriptDraft.jurisdiction_id == jurisdiction_id)
        )
        if not _draft_expired(draft) and isinstance(draft.form_data, dict)
    ]
    return [*forms, *_workspace_forms(session, jurisdiction_id)]


def _workspace_forms(session: Session, jurisdiction_id: UUID) -> list[dict[str, Any]]:
    """The form of each hearing's workspace in the jurisdiction. A workspace never expires, so it always counts
    (a draft's 24 hours do not apply), and it is a draft of the hearing's template: the hearing's pin
    (``template_id``, ``template_revision``) says which version its answers are for, and the ``template`` the
    web stored with them is not trusted (only its ``values`` are read). A hearing with no pin gives a template
    part with no id, so every answer counts as a choice (the safe reading, as for a template that cannot be
    found). Only ``form_data`` is read, never ``transcript``."""
    forms: list[dict[str, Any]] = []
    rows = session.exec(
        select(HearingWorkspace.form_data, Hearing.template_id, Hearing.template_revision)
        .join(Hearing, Hearing.id == HearingWorkspace.hearing_id)  # type: ignore[arg-type]
        .where(Hearing.jurisdiction_id == jurisdiction_id)
    )
    for form_data, template_id, template_revision in rows:
        if not isinstance(form_data, dict):
            continue
        form = dict(form_data)
        stored = form.get("template")
        values = stored.get("values") if isinstance(stored, dict) else None
        if isinstance(values, dict):
            form["template"] = {
                "id": str(template_id) if template_id is not None else None,
                "revision": template_revision,
                "values": values,
            }
        else:
            form.pop("template", None)
        forms.append(form)
    return forms


def _live_drafts(session: Session, jurisdiction_id: UUID) -> list[dict[str, Any]]:
    """The template part (id, revision, values) of each unfinished decision in the
    jurisdiction made from a template."""
    return [
        form["template"] for form in _live_forms(session, jurisdiction_id) if isinstance(form.get("template"), dict)
    ]


def _template_id(template: dict[str, Any]) -> UUID | None:
    try:
        return UUID(str(template.get("id")))
    except ValueError:
        return None


def _draft_versions(
    session: Session, jurisdiction_id: UUID, rows: list[JurisdictionTemplate]
) -> list[tuple[str, list[TemplateField]]]:
    """The template versions the jurisdiction's unfinished decisions started with (each
    once, by the template's name, also of a deleted template), as template_version()
    serves them. A draft without a version follows the template as it is now."""
    return list(_started_versions(session, jurisdiction_id, rows, _live_drafts(session, jurisdiction_id)).values())


def _started_versions(
    session: Session, jurisdiction_id: UUID, rows: list[JurisdictionTemplate], drafts: list[dict[str, Any]]
) -> dict[tuple[UUID, str], tuple[str, list[TemplateField]]]:
    """By (template id, revision): the name and fields of each template version the
    drafts (their template parts) started with, that can still be found."""
    started: dict[UUID, set[str]] = {}
    for template in drafts:
        template_id = _template_id(template)
        if template_id is not None and isinstance(template.get("revision"), str):
            started.setdefault(template_id, set()).add(template["revision"])
    current = {row.id: row for row in rows}
    versions: dict[tuple[UUID, str], tuple[str, list[TemplateField]]] = {}
    for template_id, revisions in started.items():
        row = current.get(template_id)
        if row is not None and (now := revision_of(row.sha256, row.fields)) in revisions:
            versions[(template_id, now)] = (row.name, fields_of(row))
            revisions = revisions - {now}
        if not revisions:
            continue
        for saved in session.exec(
            select(SettingVersion).where(
                SettingVersion.kind == setting_history.KIND_TEMPLATE,
                SettingVersion.object_id == template_id,
                SettingVersion.jurisdiction_id == jurisdiction_id,
            )
        ):
            snapshot = saved.snapshot
            revision = revision_of(snapshot["sha256"], snapshot["fields"])
            if revision not in revisions:
                continue
            try:
                fields = modernise([TemplateField.model_validate(f) for f in snapshot["fields"]])
            except ValueError:
                continue
            versions[(template_id, revision)] = (row.name if row is not None else snapshot["name"], fields)
    return versions


def _drafts_needing(
    session: Session, jurisdiction_id: UUID, rows: list[JurisdictionTemplate], list_id: str
) -> list[str]:
    """The templates whose version an unfinished decision in the jurisdiction started with
    asks a required question on the list."""
    return sorted(
        {name for name, fields in _draft_versions(session, jurisdiction_id, rows) if _requires_from(fields, list_id)}
    )


def _draft_expired(draft: LiveTranscriptDraft) -> bool:
    saved_at = draft.updated_datetime or draft.created_datetime
    if saved_at.tzinfo is None:
        saved_at = saved_at.replace(tzinfo=UTC)
    return datetime.now(UTC) - saved_at > LIVE_DRAFT_MAX_AGE


@dataclass(frozen=True)
class ListUsage:
    """Where a jurisdiction's templates use its content lists, by template name: each
    list chosen from, and each part printed (an item's title is not a part)."""

    lists: dict[str, list[str]]
    parts: dict[str, dict[str, list[str]]]


def list_usage(session: Session, jurisdiction_id: UUID) -> ListUsage:
    """Which of the jurisdiction's templates (any stage) use each list and part, as they
    are now and as the versions its unfinished decisions started with (DIAAT-339): what
    a Legal Text Manager's change would affect."""
    lists: dict[str, set[str]] = {}
    parts: dict[str, dict[str, set[str]]] = {}
    rows = _templates_without_files(session, jurisdiction_id)
    # Both copies of a template with a version in progress (DIAAT-563): the working copy, and the live
    # version judges still get.
    versions = [
        *((row.name, fields_of(row)) for row in rows),
        *(_live_content(session, row) for row in rows if row.live_version is not None),
        *_draft_versions(session, jurisdiction_id, rows),
    ]
    for name, fields in versions:
        by_tag = {f.tag: f for f in fields}
        for f in fields:
            question = by_tag.get(f.question or "") if f.type == "from_list" else f
            list_id = question.content_list if question and question.type in LIST_TYPES else None
            if not list_id:
                continue
            lists.setdefault(list_id, set()).add(name)
            for part in (f.part, f.heading):
                if part and part != TITLE:
                    parts.setdefault(list_id, {}).setdefault(part, set()).add(name)
    return ListUsage(
        lists={k: sorted(v) for k, v in lists.items()},
        parts={k: {p: sorted(n) for p, n in v.items()} for k, v in parts.items()},
    )


def _strings(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value} if value else set()
    if isinstance(value, list):
        return {v for v in value if isinstance(v, str) and v}
    return set()


def items_chosen_in_drafts(session: Session, jurisdiction_id: UUID, list_id: str | None = None) -> set[str]:
    """The items the jurisdiction's unfinished decisions chose from ``list_id`` (or from
    any list): each must stay for its decision's document to be made. A template's
    answers are read with the version the decision started with (or the template as it
    is now); every answer counts when neither can be found."""
    drafts = _live_drafts(session, jurisdiction_id)
    rows = _templates_without_files(session, jurisdiction_id)
    # A draft with no version follows the template as judges get it now: its live version while a
    # new one is in progress (DIAAT-563).
    current = {row.id: _live_content(session, row)[1] for row in rows}
    versions = _started_versions(session, jurisdiction_id, rows, drafts)
    chosen: set[str] = set()
    for template in drafts:
        values = template.get("values")
        if not isinstance(values, dict):
            continue
        template_id = _template_id(template)
        revision = template.get("revision")
        if isinstance(revision, str):
            fields = versions.get((template_id, revision), (None, None))[1] if template_id else None
        else:
            fields = current.get(template_id) if template_id else None
        if fields is None:
            for value in values.values():
                chosen |= _strings(value)
            continue
        # A copy of a question on a list (asked_copy) chooses from it too.
        for f in asked_fields(fields):
            if f.type in LIST_TYPES and f.content_list and list_id in (None, f.content_list):
                chosen |= _strings(values.get(f.tag))
    return chosen


def template_texts(
    fields: list[TemplateField],
    values: dict[str, Value],
    *,
    jurisdiction_id: UUID,
    jurisdiction_name: str,
    dictated: dict[str, str],
    judge_name: str = "",
) -> tuple[dict[str, Value], dict[str, BoxContent]]:
    """The values kept, and what goes in each box. TemplateValuesError names each value
    that does not fit its field."""
    lists = by_id(jurisdiction_lists(jurisdiction_id)) if _uses_lists(fields) else {}
    kept, problems = check_values(fields, values, lists)
    if problems:
        raise TemplateValuesError(problems)
    now = datetime.now(UTC)
    texts = box_text(
        fields,
        kept,
        FillContext(
            jurisdiction_name=jurisdiction_name,
            year=now.year,
            dictated_texts=dictated,
            lists=lists,
            judge_name=judge_name,
            today=now.date(),
        ),
    )
    return kept, texts


def _uses_lists(fields: list[TemplateField]) -> bool:
    """Whether the fields read the jurisdiction's lists: only then are they looked up."""
    return any(f.content_list for f in modernise(fields))


def preview_dictated_texts(fields: list[TemplateField]) -> dict[str, str]:
    """What the preview puts where the judge's dictation goes: in each section's box,
    which section's (DIAAT-416)."""
    return {
        f.tag: (
            f"This is where the judge's dictation for “{f.label}” goes.\n\n"
            "Each paragraph the judge dictates appears here, in this box's style."
        )
        for f in dictation_sections(fields)
    }


def template_of(session: Session, code: str, template_id: UUID) -> JurisdictionTemplate:
    """One of the jurisdiction's templates, whether or not judges can choose it."""
    return _template(session, code, template_id)


def preview_source(
    session: Session, code: str, template_id: UUID, expected_version: str
) -> tuple[JurisdictionTemplate, Jurisdiction]:
    """The template to preview and its jurisdiction, whether or not judges can choose
    it yet. TemplateProblemsError while a box has no complete field."""
    row = _template(session, code, template_id)
    _check_version(row, expected_version)
    problems = field_problems(boxes_of(row), fields_of(row))
    if problems:
        raise TemplateProblemsError(problems, action="previewed")
    return row, _jurisdiction(session, code)


def preview_template(
    row: JurisdictionTemplate,
    jurisdiction: Jurisdiction,
    values: dict[str, Value],
    directory: Path,
    *,
    judge_name: str = "",
) -> Path:
    """The template filled with the admin's sample values as a judge's submission fills
    it: the .docx, saved in ``directory`` (the caller's to remove), outside the session
    that read it, as the submission does. Refused in plain words: TemplateValuesError
    for values that do not fit, AdminError when the file cannot be filled."""
    _, texts = template_texts(
        fields_of(row),
        values,
        jurisdiction_id=jurisdiction.id,
        jurisdiction_name=jurisdiction.display_name or jurisdiction.name,
        dictated=preview_dictated_texts(fields_of(row)),
        judge_name=judge_name,
    )
    try:
        return fill_template(row.content, texts, directory / "preview.docx")
    except Exception:
        logger.exception("Template preview could not be filled")
        msg = (
            "BenchNotes could not fill this Word file, so judges would not get a document "
            "from it either. Check that it opens in Word, then upload it again."
        )
        raise AdminError(msg) from None


def preview_blocks(
    row: JurisdictionTemplate,
    jurisdiction: Jurisdiction,
    values: dict[str, Value],
    directory: Path,
    *,
    judge_name: str = "",
) -> dict[str, Any]:
    """The preview's document for the screen (DIAAT-563, D10): the template filled exactly
    as ``preview_template`` fills it (the same refusals, and the same file, so the text
    on screen cannot drift from the download), read back as blocks in document order:
    ``{"blocks": [...], "dictated_tags": [...], "truncated": bool}``, the tags being those
    of the sections shown (one in a header or a shape is not).

    Where the judge's dictation goes the blocks carry the preview's sample text, marked
    ``dictated`` (and the section's ``tag``) so the page can show a placeholder. It is an
    approximation of the Word file, which stays the document a judge would get."""
    path = preview_template(row, jurisdiction, values, directory, judge_name=judge_name)
    try:
        read = read_blocks(path)
    except Exception:
        logger.exception("Template preview could not be read back")
        msg = (
            "BenchNotes could not show this Word file on screen. Download the preview to see "
            "the document a judge would get."
        )
        raise AdminError(msg) from None
    samples = preview_dictated_texts(fields_of(row))
    # A section's sample is in the box, which may share its line with other text.
    waiting = list(samples.items())
    dictated: list[str] = []
    blocks: list[dict[str, Any]] = []
    for block in read.blocks:
        out = block.as_dict()
        match = next(((tag, sample) for tag, sample in waiting if sample in block.text), None)
        if match is not None:
            waiting.remove(match)
            out["dictated"] = True
            out["tag"] = match[0]
            dictated.append(match[0])
        blocks.append(out)
    return {"blocks": blocks, "dictated_tags": dictated, "truncated": read.truncated}

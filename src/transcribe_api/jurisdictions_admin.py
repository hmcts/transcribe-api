"""Add jurisdictions without a deployment (DIAAT-322).

The admin area does this through the API (DIAAT-356: /api/admin/jurisdictions,
routes_dictation_privileged.py), with the functions here. Locally, or where a pod
can be reached, the same from the command line:

    python -m transcribe_api.jurisdictions_admin list
    python -m transcribe_api.jurisdictions_admin settings-report [--json]
    python -m transcribe_api.jurisdictions_admin put ET --name "Employment Tribunal" < et.json
    python -m transcribe_api.jurisdictions_admin put ET --name "Employment Tribunal" --stage live \
        --signed-off-by "Service lead's name" < et.json

``put`` creates or updates a jurisdiction; its settings (wording, template, features:
domain/jurisdictions.JurisdictionSettings) are validated first. It reads the settings from
standard input only: the tool opens no file named on its command line. Who holds a role in a
jurisdiction is a ``role_assignment`` row (DIAAT-382), given and taken away through the
assignment endpoints (api/routes_admin_users.py, DIAAT-383); the command line no longer does it.

DIAAT-347: a jurisdiction is switched on for everyone (``live``) only with the service lead's
sign-off recorded (``--signed-off-by``): set_stage, which templates use too.

DIAAT-547 (D36): ``settings-report`` is the dry run of migration 0027, which copies each
jurisdiction's case reference name and dictation guidance into the new settings. It prints, per
jurisdiction, the old values, what the new settings would be and what a person must look at (a blank
or generic case reference name, a value over the new maximum), and writes nothing. Run it in AAT before
the migration runs there.

DIAAT-348: every save is kept as a version (setting_history.py), and an earlier one's
content can be saved again (restore_jurisdiction).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

if TYPE_CHECKING:
    from sqlmodel.sql.expression import SelectOfScalar

from transcribe_api import setting_history
from transcribe_api.domain.auth.permissions import ROLE_JURISDICTION_ADMIN as ASSIGNED_ADMIN
from transcribe_api.domain.jurisdictions import (
    CASE_REFERENCE_WORDING_KEY,
    DICTATION_GUIDANCE_WORDING_KEY,
    MAX_CASE_REFERENCE_LENGTH,
    MAX_DICTATION_GUIDANCE_LENGTH,
    NEW_SETTING_KEYS,
    STAGE_DRAFT,
    STAGE_LIVE,
    STAGES,
    WORDING_KEYS,
    JurisdictionSettings,
    keep_unsent,
    mirror_pairs,
    new_settings_record,
    parse_settings,
    readiness_problems,
    reconcile_pairs,
    resolved_settings,
    stored_settings,
)
from transcribe_api.domain.models_dictation import Jurisdiction, JurisdictionTemplate, RoleAssignment


class AdminError(Exception):
    """A refusal to show the operator, not a crash."""


class NotFoundError(AdminError):
    """No such jurisdiction."""


class ConflictError(AdminError):
    """Changed by someone else meanwhile: load it again and retry."""


class NotReadyError(AdminError):
    """Not ready to be switched on (DIAAT-345); ``problems`` says what is missing."""

    def __init__(self, code: str, problems: list[str]) -> None:
        self.problems = problems
        super().__init__(f"{code} is not ready to be switched on. {' '.join(problems)}")


def _admin_counts(session: Session) -> dict:
    """Its administrators, signed in or pending, by jurisdiction."""
    return dict(
        session.exec(
            select(RoleAssignment.jurisdiction_id, func.count(RoleAssignment.id))
            .where(RoleAssignment.role == ASSIGNED_ADMIN)
            .group_by(RoleAssignment.jurisdiction_id)
        ).all()
    )
class NotSignedOffError(AdminError):
    """Switched on for everyone without the service lead's sign-off (DIAAT-347)."""

    def __init__(self) -> None:
        super().__init__(
            "Record the service lead's sign-off before switching it on for everyone: "
            "their name, and that they have signed it off."
        )


MAX_SIGN_OFF_NAME = 200


class SignOff(NamedTuple):
    """The service lead's sign-off for going live (DIAAT-347): who signed it off, and
    the admin who recorded it (None from the command line)."""

    service_lead: str
    recorded_by: UUID | None = None


def set_stage(row: Jurisdiction | JurisdictionTemplate, stage: str, sign_off: SignOff | None) -> None:
    """Move a jurisdiction or template to ``stage``. Going live needs ``sign_off``
    (NotSignedOffError), which is recorded with the time; one already live keeps the
    sign-off it went live with. Leaving live clears it: it is asked for again."""
    if stage == STAGE_LIVE and row.stage != STAGE_LIVE:
        name = " ".join((sign_off.service_lead if sign_off else "").split())
        if not name:
            raise NotSignedOffError
        row.signed_off_by = name[:MAX_SIGN_OFF_NAME]
        row.signed_off_at = datetime.now(UTC)
        row.signed_off_recorded_by = sign_off.recorded_by if sign_off else None
    elif stage != STAGE_LIVE:
        row.signed_off_by = None
        row.signed_off_at = None
        row.signed_off_recorded_by = None
    row.stage = stage


def sign_off_record(row: Jurisdiction | JurisdictionTemplate) -> dict | None:
    """The sign-off it went live with, for the admin area: the service lead and when."""
    if row.signed_off_by is None:
        return None
    at = row.signed_off_at
    return {"service_lead": row.signed_off_by, "signed_off_at": at.isoformat() if at else None}


def _admin_count(session: Session, jurisdiction_id) -> int:
    return _admin_counts(session).get(jurisdiction_id, 0)


def _optional_text(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _locked(query: SelectOfScalar[Jurisdiction]) -> SelectOfScalar[Jurisdiction]:
    """A jurisdiction read to change, locked until the commit against other changes to
    it, but not against rows added that point at it (FOR NO KEY UPDATE: its key never
    changes). A template uploaded or a draft saved meanwhile, which can hold the legal
    wording's lock that a change to its settings waits for, is not then held up by the
    change in turn (a deadlock)."""
    return query.with_for_update(key_share=True).execution_options(populate_existing=True)


def _jurisdiction(session: Session, code: str, *, lock: bool = False) -> Jurisdiction:
    """``lock``: locked until the commit (_locked), and read afresh once the lock is
    held, not taken from what this session read before (which may predate a change)."""
    code = code.strip().upper()
    query = select(Jurisdiction).where(Jurisdiction.code == code)
    if lock:
        query = _locked(query)
    row = session.exec(query).first()
    if row is None:
        msg = f"No jurisdiction {code}"
        raise NotFoundError(msg)
    return row


def wording_and_version(session: Session, code: str) -> tuple[dict[str, str], str]:
    """A jurisdiction's stored wording and its version, from the one read: a version
    newer than the wording shown would let a save undo the change between them."""
    row = _jurisdiction(session, code)
    return dict((row.settings or {}).get("wording") or {}), version(row)


def version(row: Jurisdiction) -> str:
    """When ``row`` last changed, as the admin area's editor saw it: a save naming an
    older version is refused (ConflictError) instead of undoing someone's change."""
    stamp = row.updated_datetime
    if stamp is None:
        return ""
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(UTC).replace(tzinfo=None)
    return stamp.isoformat()


def put_jurisdiction(
    session: Session,
    code: str,
    name: str,
    settings: dict,
    *,
    enabled: bool | None = None,
    expected_version: str | None = None,
    stage: str | None = None,
    display_name: str | None = None,
    service: str | None = None,
    sign_off: SignOff | None = None,
    saved_by: UUID | None = None,
) -> str:
    """Create or update a jurisdiction, kept as a version saved by ``saved_by`` (None:
    the command line). ``enabled`` left as None keeps its current value (a
    new jurisdiction: enabled, a draft), so updating the wording cannot re-enable a disabled
    jurisdiction. So are the stage, the display name and the service (blank: none).

    It leaves draft only when it is ready (NotReadyError): its required screen wording set,
    what a case reference is called (the new setting, else the old key), and an administrator
    assigned. It goes live only with ``sign_off`` (NotSignedOffError,
    set_stage).

    ``expected_version``: the version the caller edited ("" for a new one). If the
    jurisdiction has changed since (or exists already), nothing is written."""
    code = code.strip().upper()
    if not code.isalnum() or len(code) > 16:
        msg = "The code must be letters and digits, at most 16"
        raise AdminError(msg)
    if stage is not None and stage not in STAGES:
        msg = f"The stage must be one of {', '.join(STAGES)}"
        raise AdminError(msg)
    try:
        checked = JurisdictionSettings.model_validate(settings)
    except ValueError as exc:
        msg = f"Invalid settings: {exc}"
        raise AdminError(msg) from None
    # Locked until the commit, so two saves of the same version cannot both pass.
    row = session.exec(_locked(select(Jurisdiction).where(Jurisdiction.code == code))).first()
    created = row is None
    if expected_version is not None and (version(row) if row is not None else "") != expected_version:
        msg = (
            f"{code} already exists"
            if not expected_version
            else f"{code} was changed by someone else meanwhile; load it again"
        )
        raise ConflictError(msg)
    # The settings as they are to be stored: a new setting the body does not send keeps its
    # stored value (a page from before cannot erase it), then each (new, old) pair is
    # mirrored (D36).
    stored = parse_settings(None if row is None else row.settings, code)
    final = mirror_pairs(stored, keep_unsent(settings, checked, stored))
    validated = stored_settings(final)
    if created:
        row = Jurisdiction(code=code, name=name, settings=validated, enabled=True, stage=STAGE_DRAFT)
    else:
        setting_history.catch_up(session, row)
    if stage is not None and stage != STAGE_DRAFT and row.stage == STAGE_DRAFT:
        admins = 0 if created else _admin_count(session, row.id)
        problems = readiness_problems(final, admin_count=admins)
        if problems:
            session.rollback()  # the lock
            raise NotReadyError(code, problems)
    row.name = name
    if display_name is not None:
        row.display_name = _optional_text(display_name)
    if service is not None:
        row.service = _optional_text(service)
    row.settings = validated
    if enabled is not None:
        row.enabled = enabled
    if stage is not None:
        try:
            set_stage(row, stage, sign_off)
        except NotSignedOffError:
            session.rollback()  # the lock
            raise
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by)
    try:
        session.commit()
    except IntegrityError:  # created by someone else at the same moment
        session.rollback()
        msg = f"{code} already exists"
        raise ConflictError(msg) from None
    return f"{'Created' if created else 'Updated'} {code}"


def _without_new_keys(settings: dict | None) -> dict:
    """A row's settings as stored, less the new settings (which a save writes afresh)."""
    return {key: value for key, value in (settings or {}).items() if key not in NEW_SETTING_KEYS}


class WordingSaved(NamedTuple):
    """A wording save, all read under its lock: the wording it replaced, the wording
    stored, and the version that names it (a later read could name someone else's)."""

    before: dict[str, str]
    wording: dict[str, str]
    version: str


def set_wording(
    session: Session,
    code: str,
    wording: dict[str, str],
    *,
    expected_version: str | None = None,
    saved_by: UUID | None = None,
) -> WordingSaved:
    """Replace a jurisdiction's wording only (DIAAT-356: what its own admins change).
    Every key sent is checked, blank or not; blank text means the default. The rest
    of the stored settings is kept as stored, including anything this release does
    not know (a newer release's template, during a rolling deploy). A stale
    ``expected_version`` is refused (ConflictError), as for put_jurisdiction."""
    row = _jurisdiction(session, code, lock=True)
    if expected_version is not None and version(row) != expected_version:
        msg = f"{row.code}'s wording was changed by someone else meanwhile; load it again"
        raise ConflictError(msg)
    trimmed = {key: text.strip() for key, text in wording.items()}
    try:
        JurisdictionSettings(wording=trimmed)
    except ValueError as exc:
        msg = f"Invalid wording: {exc}"
        raise AdminError(msg) from None
    kept = {key: text for key, text in trimmed.items() if text}
    before = dict((row.settings or {}).get("wording") or {})
    # An old key that changed is copied to its new setting (D36), which is otherwise kept.
    stored = parse_settings(row.settings, row.code)
    final = mirror_pairs(
        stored,
        JurisdictionSettings.model_construct(
            wording=kept,
            features=stored.features,
            case_reference=stored.case_reference,
            dictation_stop_guidance=stored.dictation_stop_guidance,
        ),
    )
    kept = final.wording
    setting_history.catch_up(session, row)
    row.settings = {**_without_new_keys(row.settings), "wording": kept, **new_settings_record(final)}
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by)
    session.flush()
    session.refresh(row)  # the version as stored, still under the lock
    saved = WordingSaved(before, kept, version(row))
    session.commit()
    return saved


def restore_jurisdiction(
    session: Session, code: str, number: int, *, expected_version: str, saved_by: UUID | None = None
) -> Jurisdiction:
    """Go back to version ``number`` (DIAAT-348): its names, service and settings saved
    again, as a new version. Who sees the jurisdiction (its stage, whether it is on, its
    sign-off) stays as it is now, so, as for a save that keeps the stage, readiness is not
    checked again. Wording this release no longer has is left out. A stale
    ``expected_version`` is refused (ConflictError), as for a save."""
    row = _jurisdiction(session, code, lock=True)
    if version(row) != expected_version:
        msg = f"{row.code} was changed by someone else meanwhile; load it again"
        raise ConflictError(msg)
    earlier = setting_history.version_of(session, setting_history.KIND_JURISDICTION, row.id, number)
    if earlier is None:
        msg = f"{row.code} has no version {number}"
        raise NotFoundError(msg)
    snapshot = earlier.snapshot
    settings = dict(snapshot.get("settings") or {})
    settings["wording"] = {key: text for key, text in (settings.get("wording") or {}).items() if key in WORDING_KEYS}
    try:
        validated = JurisdictionSettings.model_validate(settings)
    except ValueError as exc:
        msg = f"Version {number} cannot be put back: {exc}"
        raise AdminError(msg) from None
    setting_history.catch_up(session, row)
    row.name = snapshot.get("name") or row.name
    row.display_name = snapshot.get("display_name")
    row.service = snapshot.get("service")
    # A version from before the new settings has none: the old keys stay the source until
    # they are set again (D36).
    row.settings = stored_settings(reconcile_pairs(validated))
    row.updated_datetime = datetime.now(UTC)
    session.add(row)
    setting_history.record(session, row, saved_by, restored_from=number)
    session.commit()
    session.refresh(row)
    return row


def _member_counts(session: Session) -> dict:
    """Members by jurisdiction: people, not roles (someone who is both is one member)."""
    members: dict = {}
    for jurisdiction_id, user_id, pending_email in session.exec(
        select(RoleAssignment.jurisdiction_id, RoleAssignment.user_id, RoleAssignment.pending_email).where(
            RoleAssignment.jurisdiction_id.is_not(None)
        )
    ).all():
        members.setdefault(jurisdiction_id, set()).add(user_id or pending_email)
    return {jurisdiction_id: len(people) for jurisdiction_id, people in members.items()}


def jurisdictions_overview(session: Session) -> list[dict]:
    """Every jurisdiction, with its settings, how many members it has, and what stops it
    being switched on (``problems``, DIAAT-345)."""
    counts = _member_counts(session)
    admins = _admin_counts(session)
    return [
        {
            "code": row.code,
            "name": row.name,
            "display_name": row.display_name,
            "service": row.service,
            "stage": row.stage,
            "sign_off": sign_off_record(row),
            "enabled": row.enabled,
            "settings": row.settings,
            # D36: the four settings as the screens read them (new, else the old key).
            "resolved_settings": resolved_settings(parse_settings(row.settings, row.code)).model_dump(),
            "member_count": counts.get(row.id, 0),
            "problems": readiness_problems(parse_settings(row.settings, row.code), admin_count=admins.get(row.id, 0)),
            "version": version(row),
        }
        for row in session.exec(select(Jurisdiction).order_by(Jurisdiction.name)).all()
    ]


def list_jurisdictions(session: Session) -> str:
    counts = _member_counts(session)
    lines = []
    for row in session.exec(select(Jurisdiction).order_by(Jurisdiction.code)).all():
        lines.append(
            f"{row.code}\t{row.name}\t{row.stage}\t{counts.get(row.id, 0)} member(s)\t"
            f"{'enabled' if row.enabled else 'disabled'}"
        )
    return "\n".join(lines) or "No jurisdictions"


# Words that say nothing about a jurisdiction's own name for a case reference (compared in lower case).
GENERIC_CASE_REFERENCE_NAMES = ("title", "case reference", "record")

# Flags of settings_report; the words are the same as the migration's (0027), which a test holds equal.
FLAG_BLANK_NAME = "blank_case_reference_name"
FLAG_GENERIC_NAME = "generic_case_reference_name"
FLAG_LONG_NAME = "case_reference_name_too_long"
FLAG_LONG_GUIDANCE = "dictation_guidance_too_long"
FLAG_MESSAGES = {
    FLAG_BLANK_NAME: "Case reference name is blank: a person must choose it before the jurisdiction can leave Draft.",
    FLAG_GENERIC_NAME: "Case reference name is a generic word: a person should confirm what this jurisdiction calls it.",
    FLAG_LONG_NAME: (
        f"Case reference name is over {MAX_CASE_REFERENCE_LENGTH} characters: left blank, "
        "a person must choose a shorter one."
    ),
    FLAG_LONG_GUIDANCE: (
        f"Dictation guidance is over {MAX_DICTATION_GUIDANCE_LENGTH} characters: left blank, a person must shorten it."
    ),
}


def settings_report(session: Session) -> list[dict]:
    """The dry run of migration 0027: per jurisdiction, the old ``records.column_title`` and
    ``alerts.speech_lost_guidance``, what the new settings would be, and a flag for each thing a
    person must look at. Reads only: nothing is written, and nothing is invented (a blank stays
    blank, a value too long for the new setting is left blank and flagged, never truncated)."""
    report = []
    for row in session.exec(select(Jurisdiction).order_by(Jurisdiction.code)).all():
        stored = row.settings if isinstance(row.settings, dict) else {}
        current = parse_settings(stored, row.code)
        old_name = current.wording.get(CASE_REFERENCE_WORDING_KEY, "").strip()
        old_guidance = current.wording.get(DICTATION_GUIDANCE_WORDING_KEY, "").strip()
        name, guidance = current.case_reference.name, current.dictation_stop_guidance
        flags: list[str] = []
        if not name and len(old_name) > MAX_CASE_REFERENCE_LENGTH:
            flags.append(FLAG_LONG_NAME)
        elif not name:
            name = old_name
        if not name:
            if FLAG_LONG_NAME not in flags:
                flags.append(FLAG_BLANK_NAME)
        elif name.lower() in GENERIC_CASE_REFERENCE_NAMES:
            flags.append(FLAG_GENERIC_NAME)
        if not guidance and len(old_guidance) > MAX_DICTATION_GUIDANCE_LENGTH:
            flags.append(FLAG_LONG_GUIDANCE)
        elif not guidance:
            guidance = old_guidance
        report.append(
            {
                "code": row.code,
                "stage": row.stage,
                "old": {"records.column_title": old_name, "alerts.speech_lost_guidance": old_guidance},
                "new": {
                    "case_reference": {"name": name, "example": current.case_reference.example},
                    "dictation_stop_guidance": guidance,
                },
                "flags": flags,
            }
        )
    return report


def format_settings_report(report: list[dict]) -> str:
    """``settings_report`` for a person to read, ending with how many jurisdictions need a look."""
    if not report:
        return "No jurisdictions"
    lines = []
    for entry in report:
        old, new = entry["old"], entry["new"]
        lines.append(
            f"{entry['code']} ({entry['stage']}): case reference name {old['records.column_title']!r}"
            f" -> {new['case_reference']['name']!r}; dictation guidance"
            f" {old['alerts.speech_lost_guidance']!r} -> {new['dictation_stop_guidance']!r}"
        )
        lines.extend(f"  {entry['code']}: {FLAG_MESSAGES[flag]}" for flag in entry["flags"])
    flagged = sum(1 for entry in report if entry["flags"])
    lines.append(f"{flagged} of {len(report)} jurisdiction(s) need a person to look. Nothing was written.")
    return "\n".join(lines)


def _read_settings() -> dict:
    try:
        return json.loads(sys.stdin.read())
    except json.JSONDecodeError as exc:
        msg = f"The settings are not JSON: {exc}"
        raise AdminError(msg) from None


def run(argv: list[str], session: Session) -> str:
    parser = argparse.ArgumentParser(prog="python -m transcribe_api.jurisdictions_admin", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    report = commands.add_parser(
        "settings-report", help="the dry run of the four-settings migration (0027); writes nothing"
    )
    report.add_argument("--json", action="store_true", help="as JSON")
    put = commands.add_parser("put", help="create or update a jurisdiction; its settings (JSON) on standard input")
    put.add_argument("code")
    put.add_argument("--name", required=True)
    put.add_argument(
        "--enabled", action=argparse.BooleanOptionalAction, help="(unchanged if not given; new: on)"
    )
    put.add_argument("--stage", choices=STAGES, help="who sees it (unchanged if not given; new: draft)")
    put.add_argument("--display-name", help="what users see (unchanged if not given; blank: the name)")
    put.add_argument("--service", help="the service it is for (unchanged if not given; blank: none)")
    put.add_argument("--signed-off-by", help="the service lead who signed it off: needed to make it live")
    args = parser.parse_args(argv)

    if args.command == "list":
        return list_jurisdictions(session)
    if args.command == "settings-report":
        entries = settings_report(session)
        return json.dumps(entries, indent=2) if args.json else format_settings_report(entries)
    if args.command == "put":
        return put_jurisdiction(
            session,
            args.code,
            args.name,
            _read_settings(),
            enabled=args.enabled,
            stage=args.stage,
            display_name=args.display_name,
            service=args.service,
            sign_off=SignOff(args.signed_off_by) if args.signed_off_by else None,
        )
    msg = f"unknown command {args.command}"
    raise AdminError(msg)


def main(argv: list[str] | None = None) -> int:
    from transcribe_api.runtime.db_connection import get_engine

    try:
        with Session(get_engine()) as session:
            print(run(sys.argv[1:] if argv is None else argv, session))
    except AdminError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

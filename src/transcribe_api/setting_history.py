"""Who changed a jurisdiction's settings or a template, when, and what it was before;
going back to an earlier version (DIAAT-348).

Every save adds a version (SettingVersion, numbered from 1 for each jurisdiction and
template): a copy of what was saved, by whom and when. The history compares each
version with the one before. Going back saves an earlier version's content again, as a
new version; who can see it (its stage, whether it is on, its sign-off) stays as it is
now (jurisdictions_admin.restore_jurisdiction, jurisdiction_templates.restore_template).

A save that does not go through here (the previous release's pods while this one rolls
out, or the command line) is found at the next save: the row is first recorded as it is
then (catch_up), so what each version changed from is always what was really there.
History starts with each jurisdiction's and template's first save after DIAAT-348.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy.dialects import postgresql, sqlite
from sqlmodel import Session, func, select

from transcribe_api.documents.uploaded_templates import Box, TemplateField, field_problems, modernise
from transcribe_api.domain.models_dictation import (
    Jurisdiction,
    JurisdictionTemplate,
    SettingVersion,
    TemplateFile,
    User,
)

if TYPE_CHECKING:
    from transcribe_api.jurisdiction_templates import TemplateVersion

KIND_JURISDICTION = "jurisdiction"
KIND_TEMPLATE = "template"

# What going back puts back: the content. Who can see it stays as it is now.
RESTORED = {
    KIND_JURISDICTION: ("name", "display_name", "service", "settings"),
    KIND_TEMPLATE: ("name", "service", "file_name", "sha256", "boxes", "fields"),
}


def kind_of(row: Jurisdiction | JurisdictionTemplate) -> str:
    return KIND_TEMPLATE if isinstance(row, JurisdictionTemplate) else KIND_JURISDICTION


def _jurisdiction_id(row: Jurisdiction | JurisdictionTemplate) -> UUID:
    return row.jurisdiction_id if isinstance(row, JurisdictionTemplate) else row.id


def snapshot_of(row: Jurisdiction | JurisdictionTemplate) -> dict[str, Any]:
    """What a version keeps: everything an admin sets. A template's file by its SHA-256
    (template_file).

    A template with a version in progress (``live_version`` set, DIAAT-563, D32) keeps the working
    copy, as the row's own columns are it: its ``stage`` is the version's own (``revision_stage``,
    not the live version's, which the row's ``stage`` is), so a Draft or Test version is never
    taken for a Live one, and ``revision_stage`` and ``live_version`` are written, only when set,
    so every other snapshot is as it always was."""
    common = {"name": row.name, "service": row.service, "stage": row.stage, "signed_off_by": row.signed_off_by}
    if isinstance(row, JurisdictionTemplate):
        snapshot = {
            **common,
            "file_name": row.file_name,
            "sha256": row.sha256,
            "boxes": row.boxes,
            "fields": row.fields,
        }
        if row.live_version is not None:
            snapshot["stage"] = row.revision_stage or row.stage
            snapshot["live_version"] = row.live_version
            if row.revision_stage is not None:
                snapshot["revision_stage"] = row.revision_stage
        return snapshot
    return {**common, "display_name": row.display_name, "enabled": row.enabled, "settings": row.settings or {}}


def _latest(session: Session, kind: str, object_id: UUID) -> SettingVersion | None:
    return session.exec(
        select(SettingVersion)
        .where(SettingVersion.kind == kind, SettingVersion.object_id == object_id)
        .order_by(SettingVersion.number.desc())  # type: ignore[attr-defined]
        .limit(1)
    ).first()


def latest_number(session: Session, row: Jurisdiction | JurisdictionTemplate) -> int | None:
    """The number of the row's latest saved version, or None when it has none."""
    latest = _latest(session, kind_of(row), row.id)
    return latest.number if latest is not None else None


def _add(
    session: Session,
    row: Jurisdiction | JurisdictionTemplate,
    *,
    saved_by: UUID | None,
    saved_at: datetime,
    restored_from: int | None = None,
) -> None:
    kind = kind_of(row)
    snapshot = snapshot_of(row)
    if isinstance(row, JurisdictionTemplate):
        _keep_file(session, row.sha256, row.content)
    number = session.exec(
        select(func.coalesce(func.max(SettingVersion.number), 0)).where(
            SettingVersion.kind == kind, SettingVersion.object_id == row.id
        )
    ).one()
    session.add(
        SettingVersion(
            kind=kind,
            object_id=row.id,
            jurisdiction_id=_jurisdiction_id(row),
            number=number + 1,
            snapshot=snapshot,
            saved_by=saved_by,
            saved_at=saved_at,
            restored_from=restored_from,
        )
    )


def _keep_file(session: Session, sha256: str, content: bytes) -> None:
    """Keep a template file once: the same file saved at the same moment by another
    admin is not a clash (it is the same bytes)."""
    insert = postgresql.insert if session.get_bind().dialect.name == "postgresql" else sqlite.insert
    session.execute(insert(TemplateFile).values(sha256=sha256, content=content).on_conflict_do_nothing())


def catch_up(session: Session, row: Jurisdiction | JurisdictionTemplate) -> None:
    """Before a save, under the row's lock: record the row as it is, if the history does
    not have it (its first save since DIAAT-348, or a save that did not come through
    here), with no one as the saver and the time it last changed. Written at once (the
    row is not changed yet), so the save's own version comes after it."""
    latest = _latest(session, kind_of(row), row.id)
    if latest is None or latest.snapshot != snapshot_of(row):
        _add(session, row, saved_by=None, saved_at=row.updated_datetime or datetime.now(UTC))
        session.flush()


def record(
    session: Session,
    row: Jurisdiction | JurisdictionTemplate,
    saved_by: UUID | None,
    *,
    restored_from: int | None = None,
) -> None:
    """After a save's changes, before its commit: the new version. A save that changed
    nothing adds none. Written by the save's commit, with it: a lookup here writes nothing
    first (a clash is then the commit's, as without the history)."""
    with session.no_autoflush:
        latest = _latest(session, kind_of(row), row.id)
        if restored_from is not None or latest is None or latest.snapshot != snapshot_of(row):
            _add(session, row, saved_by=saved_by, saved_at=datetime.now(UTC), restored_from=restored_from)


def version_of(session: Session, kind: str, object_id: UUID, number: int) -> SettingVersion | None:
    return session.exec(
        select(SettingVersion).where(
            SettingVersion.kind == kind, SettingVersion.object_id == object_id, SettingVersion.number == number
        )
    ).first()


def file_of(session: Session, sha256: str) -> bytes | None:
    stored = session.get(TemplateFile, sha256)
    return stored.content if stored else None


def _flat(kind: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """A version's settings one by one, as the history names them: ``settings.wording.<key>``,
    ``fields.<tag>.<what>``. A template's file is its name and the start of its SHA-256,
    so a new file of the same name shows."""
    flat = {key: snapshot.get(key) for key in ("name", "service", "stage", "signed_off_by")}
    if kind == KIND_TEMPLATE:
        flat["file"] = f"{snapshot.get('file_name')} ({str(snapshot.get('sha256'))[:8]})"
        fields = snapshot.get("fields") or []
        flat["field_order"] = [f.get("tag") for f in fields]
        for f in fields:
            for what, value in f.items():
                if what != "tag":
                    flat[f"fields.{f.get('tag')}.{what}"] = value
        return flat
    flat["display_name"] = snapshot.get("display_name")
    flat["enabled"] = snapshot.get("enabled")
    settings = snapshot.get("settings") or {}
    for key, value in settings.items():
        if isinstance(value, dict):
            for inner, text in value.items():
                flat[f"settings.{key}.{inner}"] = text
        else:
            flat[f"settings.{key}"] = value
    return flat


# The new settings (D36), in words. The old wording keys keep the phrases the admin area has
# for them (the web names them from GET /admin/jurisdictions/wording-keys).
SETTING_WORDS = {
    "settings.case_reference.name": "Case reference name",
    "settings.case_reference.example": "Example case reference",
    "settings.dictation_stop_guidance": "What to do if dictation stops",
}


def _quoted(value: Any) -> str:
    return "none" if value in (None, "") else f"\u201c{value}\u201d"


def _in_words(setting: str, before: Any, after: Any) -> dict[str, str]:
    """``label`` and ``summary`` for a new setting ("Case reference name: was “Title”, now
    “Appeal number”"); nothing for any other."""
    label = SETTING_WORDS.get(setting)
    if label is None:
        return {}
    return {"label": label, "summary": f"{label}: was {_quoted(before)}, now {_quoted(after)}"}


def changes(kind: str, before: dict[str, Any] | None, after: dict[str, Any]) -> list[dict[str, Any]]:
    """What a version changed from the one before: each setting with what it was and
    what it became. None for the first version: nothing is known from before it."""
    old, new = _flat(kind, before or {}), _flat(kind, after)
    return [
        {"setting": key, "before": old.get(key), "after": new.get(key), **_in_words(key, old.get(key), new.get(key))}
        for key in [*new, *(k for k in old if k not in new)]
        if old.get(key) != new.get(key)
    ]


def history(session: Session, row: Jurisdiction | JurisdictionTemplate) -> list[dict[str, Any]]:
    """Its versions, newest first: who saved each and when, and what it changed."""
    kind = kind_of(row)
    versions = session.exec(
        select(SettingVersion)
        .where(SettingVersion.kind == kind, SettingVersion.object_id == row.id)
        .order_by(SettingVersion.number)  # type: ignore[arg-type]
    ).all()
    savers = {v.saved_by for v in versions if v.saved_by is not None}
    users = {u.id: u for u in session.exec(select(User).where(User.id.in_(savers))).all()} if savers else {}  # type: ignore[union-attr]
    restored = RESTORED[kind]
    now = {key: value for key, value in snapshot_of(row).items() if key in restored}
    out = []
    previous: SettingVersion | None = None
    for v in versions:
        user = users.get(v.saved_by) if v.saved_by else None
        out.append(
            {
                "number": v.number,
                "saved_at": v.saved_at,
                "saved_by": {"id": str(user.id), "email": user.email, "name": user.name} if user else None,
                "restored_from": v.restored_from,
                "first": previous is None,
                # Going back to it would change nothing: its content is what is there now.
                "content_as_now": {key: v.snapshot.get(key) for key in restored} == now,
                "changes": [] if previous is None else changes(kind, previous.snapshot, v.snapshot),
            }
        )
        previous = v
    return out[::-1]


def snapshot_template_version(
    session: Session, row: JurisdictionTemplate, number: int, *, with_file: bool = True
) -> TemplateVersion | None:
    """Version ``number`` of the template as a judge's form and document are made from it
    (``TemplateVersion``), read from the history: how a Live template's live version is served
    while a new one is being worked on (DIAAT-563, D32), and a version a draft started with
    (jurisdiction_templates.template_version). None when it cannot be used: there is no such
    version, its fields cannot be read, a box has no complete field, or its file is not kept
    (a version is never deleted, so only the last is possible for a damaged history). The file
    is read with it unless ``with_file`` is false (a list of templates does not need it)."""
    found = version_of(session, KIND_TEMPLATE, row.id, number)
    if found is None:
        return None
    return version_from_snapshot(session, row.id, found.snapshot, with_file=with_file)


def version_from_snapshot(
    session: Session,
    template_id: UUID,
    snapshot: dict[str, Any],
    *,
    revision: str | None = None,
    with_file: bool = True,
) -> TemplateVersion | None:
    """``snapshot_template_version`` for a snapshot already read. ``revision`` is the one the
    caller matched it by, else it is worked out from the snapshot's file and fields."""
    from transcribe_api.jurisdiction_templates import TemplateVersion, revision_of

    try:
        fields = modernise([TemplateField.model_validate(f) for f in snapshot["fields"]])
    except ValueError:
        return None
    if field_problems([Box.from_record(b) for b in snapshot["boxes"]], fields):
        return None
    content = file_of(session, snapshot["sha256"]) if with_file else None
    if with_file and content is None:
        return None
    return TemplateVersion(
        id=template_id,
        name=snapshot["name"],
        service=snapshot.get("service"),
        sha256=snapshot["sha256"],
        fields=fields,
        revision=revision or revision_of(snapshot["sha256"], snapshot["fields"]),
        content=content,
    )

"""The jurisdiction a user is working in (DIAAT-322, DIAAT-390).

Which jurisdiction (and role) a user works as is chosen after sign-in and carried in their
BenchNotes token (api/routes_session.py: ``PUT /api/me/context``, ``GET /api/me/permissions``);
``GET /api/jurisdictions/me`` and ``PUT /api/jurisdictions/active`` that used to say and
change it are gone.

``GET /api/jurisdictions/current`` is the active jurisdiction's own setup: what the web app
loads once a context is chosen (its features, its wording, and its settings: the case
reference name and example and the dictation guidance, each the new setting or else the old
wording key it replaces).

A jurisdiction's screen wording is edited only by the JurisdictionSuperAdministrator, from the
Jurisdictions screen (``/api/admin/jurisdictions/{code}/wording``, DIAAT-406); the models it shares are
here.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel
from sqlmodel import Session

from transcribe_api import jurisdiction_templates
from transcribe_api.documents.content_lists import ContentList, by_id
from transcribe_api.domain.auth.dependencies_dictation import (
    get_active_jurisdiction,
    require_permission,
)
from transcribe_api.domain.jurisdictions import (
    ActiveJurisdiction,
    JurisdictionFeatures,
    ResolvedSettings,
    resolved_settings,
)
from transcribe_api.runtime.db_connection import get_engine

router = APIRouter(tags=["jurisdictions"])


class CurrentJurisdiction(BaseModel):
    code: str
    # What users see: the display name, else the name (DIAAT-345).
    name: str
    # Retired with the IAC's built-in decision template: always null, for pages from
    # before, which read it.
    template: None = None
    features: JurisdictionFeatures
    # Kept unchanged for pages from before the four settings (DIAAT-564).
    wording: dict[str, str]
    # D36: the four settings, resolved: the new setting, else the old wording key it replaces.
    settings: ResolvedSettings


# A plain def: FastAPI runs it in the threadpool, as the lookup is synchronous.
@router.get("/jurisdictions/current", response_model=CurrentJurisdiction)
def current_jurisdiction(
    response: Response,
    _user=Depends(require_permission("app.access")),
    active: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> CurrentJurisdiction:
    """The jurisdiction the user is acting in: its features and wording. 403
    ``context_required`` before a context is chosen, and ``no_jurisdiction`` for a role
    that has none (the global one)."""
    response.headers["Cache-Control"] = "no-store"
    settings = active.settings
    return CurrentJurisdiction(
        code=active.code,
        name=active.current.shown_name,
        features=settings.features,
        wording=settings.wording,
        settings=resolved_settings(settings),
    )


class JurisdictionWording(BaseModel):
    code: str
    name: str
    # Each key the jurisdiction can set, with what it is for.
    keys: dict[str, str]
    wording: dict[str, str]
    # Sent back with a save: a change made meanwhile is refused (409), not undone.
    version: str


class WordingUpdate(BaseModel):
    wording: dict[str, str]
    version: str | None = None


# DIAAT-344: the uploaded templates a judge can choose ---------------------------------


class TemplateOption(BaseModel):
    value: str
    label: str


class TemplateFormField(BaseModel):
    """One field of the Hearing Details form, as the template's admin set it up."""

    tag: str
    label: str
    type: str
    required: bool
    options: list[TemplateOption]
    # DIAAT-340: "judge_name": the form starts with the signed-in judge's name.
    prefill: str | None = None
    # DIAAT-438: the question is shown without its title (screen readers still read it).
    hide_label: bool = False
    # A Same as another box box repeating a question: that question's tag. The form
    # starts it with the answer given there; the judge can change it.
    same_as: str | None = None
    # The headed section of the form the question is in; None: the default group.
    group: str | None = None
    # DIAAT-526: Choose one or Choose several also offers "Other", for the judge's own
    # text: sent as the answer itself (a string, or one more entry in the list).
    other: bool = False


class TemplateSection(BaseModel):
    """A dictation section (DIAAT-416): a box the judge's dictation goes in."""

    tag: str
    label: str


class AvailableTemplate(BaseModel):
    id: str
    name: str
    service: str | None
    fields: list[TemplateFormField]
    # The sections the judge dictates into, in the template's order: with several,
    # the judge chooses which they are dictating.
    sections: list[TemplateSection]
    # DIAAT-339: this version of it, which a draft keeps and its submission names.
    revision: str
    # Where the version offered is at, as stored: "test" is for the jurisdiction's test group and
    # administrators only (DIAAT-347), "live" for every judge. Never "draft": a Draft is offered to
    # no judge. Additive (DIAAT-547, New hearing): None when it is not known (an older stored
    # version), and clients that do not read it are not affected.
    stage: Literal["live", "test"] | None = None


def template_forms(
    templates: list[jurisdiction_templates.TemplateVersion],
    jurisdiction_id: UUID,
    *,
    with_retired: bool = False,
) -> list[AvailableTemplate]:
    """Each template's Hearing Details form: the fields a judge fills (not those
    BenchNotes fills), in the admin's order. A question choosing from a content list
    offers its items, as the jurisdiction's Legal Text Manager keeps them, by their
    titles: not those retired, except ``with_retired`` (a draft's version, which may
    have chosen one before it was retired, and can still make its document)."""
    lists: dict[str, ContentList] | None = None
    result = []
    for template in templates:
        form_fields = []
        for f in jurisdiction_templates.judge_fields(template.fields):
            if f.content_list:
                if lists is None:
                    lists = by_id(jurisdiction_templates.jurisdiction_lists(jurisdiction_id))
                found = lists.get(f.content_list)
                items = (found.items if with_retired else found.offered) if found else []
                options = [
                    TemplateOption(value=i.id, label=f"{i.title} (no longer offered)" if i.retired else i.title)
                    for i in items
                ]
            else:
                options = [TemplateOption(value=o, label=o) for o in f.options]
            form_fields.append(
                TemplateFormField(
                    tag=f.tag,
                    label=f.label,
                    type=f.type,
                    required=f.required,
                    options=options,
                    prefill=f.prefill,
                    hide_label=f.hide_label,
                    same_as=f.same_as,
                    group=f.group,
                    other=f.other,
                )
            )
        sections = [
            TemplateSection(tag=f.tag, label=f.label)
            for f in jurisdiction_templates.dictation_sections(template.fields)
        ]
        result.append(
            AvailableTemplate(
                id=str(template.id),
                name=template.name,
                service=template.service,
                fields=form_fields,
                sections=sections,
                revision=template.revision,
                stage=template.stage if template.stage in ("live", "test") else None,
            )
        )
    return result


@router.get("/jurisdictions/templates", response_model=list[AvailableTemplate])
def available_templates(
    user=Depends(require_permission("recording.own", "dictation.use")),
    active: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> list[AvailableTemplate]:
    """The templates the user can choose in the jurisdiction they are working in, with the
    fields each asks for: live ones, and those in test for its test group and
    administrators (DIAAT-347)."""
    with Session(get_engine()) as session:
        templates = jurisdiction_templates.available_templates(session, active.id, user.id)
    # Outside the session: the content lists are read in their own.
    return template_forms(templates, active.id)


@router.get("/jurisdictions/templates/{template_id}/revisions/{revision}", response_model=AvailableTemplate)
def template_revision(
    template_id: UUID,
    revision: str = Path(max_length=64),
    user=Depends(require_permission("recording.own", "dictation.use")),
    active: ActiveJurisdiction = Depends(get_active_jurisdiction),
) -> AvailableTemplate:
    """DIAAT-339: the template's form as a draft started with it (``revision``), to finish
    that draft once the template has changed or been switched off. 404 when the user
    could never choose that version."""
    with Session(get_engine()) as session:
        template = jurisdiction_templates.template_version(session, active.id, template_id, user.id, revision)
    if template is None:
        raise HTTPException(status_code=404, detail="That version of the template is not available.")
    (form,) = template_forms([template], active.id, with_retired=True)
    return form

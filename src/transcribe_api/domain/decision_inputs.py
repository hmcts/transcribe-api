"""What a stored decision is built from, read from the hearing's own data (DIAAT-562, DIAAT-554, D30; spec ``decision-5``).

``load_working_data`` is **the one seam to the hearing store**: the only place that knows where a hearing keeps the
template it started with, the judge's Details answers, the dictation by section and the notes. Everything else in the
decision area works from ``HearingWorkingData``, so if the hearing store names or shapes things differently, this is
the one function that changes.

Where the data is (``backend-4`` and ``backend-16``):

* the template pin: the ``hearing`` row's ``template_id`` and ``template_revision``. The hearing's pin is authoritative;
  the ``id`` and ``revision`` a workspace's ``form_data.template`` may carry are **not** trusted (a judge may have
  changed template since, and the answers would then belong to the old one);
* the answers: ``workspace.form_data["template"]["values"]``;
* the notes (HTML): ``workspace.form_data["notes"]``;
* the dictation: ``workspace.transcript``, ``{<section key>: [{speaker, text, timestamp, ...}]}``, read as the texts
  of each section's entries. The keys are the web app's, not the template's tags: ``box:<tag>`` for a dictated box, or
  one general section's name (``background``) where there is one box or no template yet. ``_by_box`` turns them into
  the tags the submission body carries (``dictated_texts(fields, sections, transcript, notes_html)``).

A hearing with no workspace has none of them: no answers, no dictation, no notes (the decision is then all gaps).

Nothing here writes, and nothing here logs what the judge wrote.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from sqlmodel import Session

from transcribe_api.documents.decision_model import DecisionInputs
from transcribe_api.documents.uploaded_templates import TemplateField, dictation_sections
from transcribe_api.domain import hearings
from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser

Value = str | bool | list[str] | None

# The web app's key for what was dictated into a template's box (``BOX_KEY_PREFIX`` in its dictation types).
BOX_KEY_PREFIX = "box:"


@dataclass(frozen=True)
class HearingWorkingData:
    """What a hearing holds that its decision is made from. ``template_id`` and ``template_revision`` are the hearing's
    pin (None when it has no template); ``values`` the answers by box tag, ``sections`` the text of each dictation
    entry by section key, in order, ``notes`` the judge's typed notes (HTML) or None."""

    hearing_id: UUID
    template_id: UUID | None
    template_revision: str | None
    values: dict[str, Value] = field(default_factory=dict)
    sections: dict[str, list[str]] = field(default_factory=dict)
    notes: str | None = None

    def inputs_for(
        self, template_id: UUID, template_revision: str | None, fields: list[TemplateField]
    ) -> DecisionInputs:
        """The request the document builder takes, for the template version (``fields``) the decision is pinned to.

        Answers for a box and dictation for a section that the pinned version does not have are left out, not refused: a
        stored decision is built from what the hearing holds, and a judge who changed template since answering has
        answers for another template's boxes. ``transcript`` is every kept section's text in the template's order, which
        is what ``sections`` must agree with (``sections_cover``)."""
        tags = {f.tag for f in fields}
        sections = _by_box(self.sections, [f.tag for f in dictation_sections(fields)])
        transcript = [text for f in dictation_sections(fields) for text in sections.get(f.tag, [])]
        return DecisionInputs(
            template_id=template_id,
            template_revision=template_revision,
            values={tag: value for tag, value in self.values.items() if tag in tags},
            sections=sections,
            transcript=transcript,
            notes=self.notes,
        )


def _value(value: object) -> tuple[bool, Value]:
    """Whether ``value`` is an answer of a kind the builder takes (text, yes or no, a list of texts, or nothing)."""
    if value is None or isinstance(value, (str, bool)):
        return True, value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return True, list(value)
    return False, None


def _values_of(form_data: dict) -> dict[str, Value]:
    template = form_data.get("template")
    values = template.get("values") if isinstance(template, dict) else None
    if not isinstance(values, dict):
        return {}
    kept: dict[str, Value] = {}
    for tag, value in values.items():
        ok, clean = _value(value)
        if ok and isinstance(tag, str):
            kept[tag] = clean
    return kept


def _by_box(sections: dict[str, list[str]], boxes: list[str]) -> dict[str, list[str]]:
    """The dictation by the tag of the dictated box (of ``boxes``, in the template's order) it prints in, as the web app
    shows it: under its own box; under another template's box, nowhere (the page lists it as "Not printed"); and
    anything kept under no box (dictated before a template was chosen, or where there is one box) first in the first."""
    if not boxes:
        return {}
    kept: dict[str, list[str]] = {tag: [] for tag in boxes}
    general: list[str] = []
    for key, texts in sections.items():
        if not key.startswith(BOX_KEY_PREFIX):
            general += texts
        elif (tag := key.removeprefix(BOX_KEY_PREFIX)) in kept:
            kept[tag] += texts
    kept[boxes[0]] = general + kept[boxes[0]]
    return {tag: texts for tag, texts in kept.items() if texts}


def _sections_of(transcript: dict) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    for tag, entries in transcript.items():
        if not isinstance(tag, str) or not isinstance(entries, list):
            continue
        sections[tag] = [
            entry["text"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("text"), str)
        ]
    return sections


def working_data_of(record: hearings.HearingRecord, workspace: object | None) -> HearingWorkingData:
    """The working data of a hearing record and its workspace row (None: none saved yet)."""
    transcript = getattr(workspace, "transcript", None)
    form_data = getattr(workspace, "form_data", None)
    form = form_data if isinstance(form_data, dict) else {}
    notes = form.get("notes")
    return HearingWorkingData(
        hearing_id=record.id,
        template_id=record.template_id,
        template_revision=record.template_revision,
        values=_values_of(form),
        sections=_sections_of(transcript) if isinstance(transcript, dict) else {},
        notes=notes if isinstance(notes, str) else None,
    )


def load_working_data(
    session: Session, hearing_id: UUID, user: AuthenticatedUser, *, jurisdiction_id: UUID | None = None
) -> HearingWorkingData | None:
    """The working data of the caller's hearing, or None when there is no such hearing of theirs (unknown, another
    judge's, or, when ``jurisdiction_id`` is given, another jurisdiction's: the caller cannot tell them apart). Reads
    one hearing row and its workspace row; writes nothing. The routes have already looked the hearing up and recorded a
    refusal (``hearings.own_hearing_recorded``); this check is the seam's own, so no caller can read another judge's data."""
    record = hearings.find_hearing(session, hearing_id)
    if record is None or record.user_id != user.id:
        return None
    if jurisdiction_id is not None and record.jurisdiction_id != jurisdiction_id:
        return None
    return working_data_of(record, hearings.get_workspace(session, hearing_id))

"""The decision as a document model, built from a template and the judge's inputs (DIAAT-547, DIAAT-562, DIAAT-539,
DIAAT-540, DIAAT-541, D10; spec ``decision-ask.md`` 2.2 and the unit ``decision-3-api-preview-gaps``).

``build_document`` is the engine of ``POST /api/decisions/preview`` (stateless: nothing is stored) and of the stored
decision (``decision-5`` onward, which passes the judge's ``edits`` and ``quotes`` and its state). It never fails on
missing answers: a required answer that is missing, an answer that does not fit, and a dictated box with no words are
**gaps**, listed for the checklist and printed in place as markers, so the page shows what the file will hold
(DA-9, D10). It makes the same texts the live renderer does (``box_text``, the call the submission route makes), so a
complete draft prints exactly what it prints today.

What the page draws, from ``DecisionDocument``:

* ``layout``: the template body in order (``template_layout.layout_of``), with each box's place; empty boxes' lines are
  dropped by ``apply_layout`` as the file drops them, and a draft with gaps begins with the line ``DRAFT – incomplete``.
* ``blocks``: one ``Block`` per box: its source (Details, the dictation, or BenchNotes), its state and its paragraphs.
* ``gaps``, ``benchnotes_filled``, ``progress``, ``incomplete``, ``notice``.

``Built.texts`` is what goes in each box of the file: the same paragraphs as the blocks, the markers included, ready for
``fill_template`` (``decision-4``). A gap question's marker is ``[<label>]``; an empty dictated box's is
``[<label>: nothing dictated yet]``. TODO(product owner): the notice line, the markers and the file name are the
product owner's decision (D10, DA-9); these are the defaults.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from transcribe_api.documents.content_lists import ContentList
from transcribe_api.documents.decision_model import (
    DRAFT_NOTICE,
    Block,
    BlockKind,
    BlockState,
    DecisionDocument,
    DecisionInputs,
    DecisionState,
    Gap,
    LayoutNode,
    LayoutRun,
    Paragraph,
    Progress,
    Quote,
    Source,
    TemplateInfo,
)
from transcribe_api.documents.template_layout import layout_of
from transcribe_api.documents.uploaded_templates import (
    NOT_ASKED,
    BoxContent,
    FillContext,
    TemplateField,
    ValueProblem,
    asked_copy,
    box_text,
    check_values_detailed,
    dictated_texts,
    dictation_sections,
    modernise,
    sections_cover,
    source_text,
    unknown_sections,
)
from transcribe_api.jurisdiction_templates import TemplateVersion

SECTIONS_CHANGED = "template_sections_changed"
SECTIONS_MISMATCH = "template_sections_mismatch"
VALUES_INVALID = "template_values_invalid"

# The words in a marker for a dictated box with nothing in it ("[Evidence: nothing dictated yet]").
NOTHING_DICTATED = "nothing dictated yet"

# The dictated box a quote goes under when the template has one (DA-15), compared without case: first the box whose tag is
# ``Evidence`` (the prototype picks it by tag, and its own template's box is labelled "The evidence"), then one whose label
# is "Evidence" or "The evidence".
QUOTE_SECTION_TAG = "evidence"
QUOTE_SECTION_LABELS = frozenset({"evidence", "the evidence"})

# The kinds of block the judge can edit in place (DA-10): not the answers to questions.
_EDITABLE: frozenset[BlockKind] = frozenset({"dictated", "written", "from_list", "same_as"})


class InputsRefused(Exception):
    """The inputs cannot make a document at all: a client bug, not a gap. ``code`` is the API's error code
    (``template_values_invalid``, ``template_sections_changed``, ``template_sections_mismatch``), ``problems`` the
    sentences naming each (tags and labels; never the judge's text)."""

    def __init__(self, code: str, message: str, problems: list[str] | None = None) -> None:
        self.code = code
        self.message = message
        self.problems = problems
        super().__init__(message)


@dataclass(frozen=True)
class Built:
    """The document, and what goes in each box of the file (gap markers included, a box with nothing is absent).

    ``derived`` holds, for each box that has an edit, the paragraphs the box would print **without** it (what the sources
    give, no gap marker): what an edit is made from, and what ``source_changed`` is judged against (DA-11)."""

    document: DecisionDocument
    texts: dict[str, BoxContent]
    derived: dict[str, list[Paragraph]] = field(default_factory=dict)
    # Quotes (DA-15): ``extras`` are the paragraphs printed after a box's own, one per quote not already inside its edit;
    # ``quoted`` is every quote that belongs to a box, in the order quoted (by id).
    extras: dict[str, list[Paragraph]] = field(default_factory=dict)
    quoted: dict[str, list[str]] = field(default_factory=dict)


def marker_of(label: str, kind: str) -> str:
    """What a gap prints in place of the box's text (DA-9): ``[<label>]``, or for a dictated box ``[<label>: nothing
    dictated yet]``."""
    return f"[{label}: {NOTHING_DICTATED}]" if kind == "dictated" else f"[{label}]"


def quote_text(quote: Quote) -> str:
    """The paragraph a quote prints: ``<speaker> said: “<text>”`` (DA-15; the time is a button on the page only)."""
    return f"{quote.speaker} said: “{quote.text}”"


def quote_target(fields: list[TemplateField]) -> TemplateField | None:
    """The dictated box a new quote goes under (DA-15, BD-decision-8-7): the one whose tag is ``Evidence``, else one labelled
    "Evidence" or "The evidence" (any case), else the first dictated box, else ``None`` (the template has nowhere to put a
    quote)."""
    sections = dictation_sections(fields)
    for section in sections:
        if section.tag.strip().casefold() == QUOTE_SECTION_TAG:
            return section
    for section in sections:
        if section.label.strip().casefold() in QUOTE_SECTION_LABELS:
            return section
    return sections[0] if sections else None


def _placed(quotes: list[Quote], fields: list[TemplateField]) -> dict[str, list[Quote]]:
    """The quotes by the dictated box they print under: their own ``section_tag`` while the template still has that box,
    else the box a new quote would go under now (a quote is never lost because the template changed)."""
    dictated = {f.tag for f in dictation_sections(fields)}
    fallback = quote_target(fields)
    placed: dict[str, list[Quote]] = {}
    for quote in quotes:
        tag = quote.section_tag if quote.section_tag in dictated else (fallback.tag if fallback else None)
        if tag is not None:
            placed.setdefault(tag, []).append(quote)
    return placed


def paragraphs_of(content: BoxContent) -> list[Paragraph]:
    """A box's content as the paragraphs it prints. Text is split on blank lines as ``fill_template`` writes it (its
    trailing whitespace dropped, line endings made ``\\n``; a single newline stays inside its paragraph); formatted
    paragraphs are kept as they are."""
    if isinstance(content, str):
        text = content.rstrip("\n\r ").replace("\r\n", "\n").replace("\r", "\n")
        return [Paragraph(text=part) for part in text.split("\n\n")]
    return [Paragraph.of(p) for p in content]


def dictated_of(fields: list[TemplateField], inputs: DecisionInputs) -> dict[str, str]:
    """Each dictated box's text, from the inputs: ``uploaded_templates.dictated_texts`` with the refusals of the
    submission route (``template_sections_changed``, ``template_sections_mismatch``)."""
    if inputs.sections is not None and (unknown := unknown_sections(fields, inputs.sections)):
        raise InputsRefused(
            SECTIONS_CHANGED,
            "This template's dictation sections have changed. Reload the page, then try again.",
            [f"No dictation section “{tag}” in this template." for tag in unknown],
        )
    if inputs.sections is not None and not sections_cover(fields, inputs.sections, inputs.transcript):
        raise InputsRefused(
            SECTIONS_MISMATCH, "What was dictated could not be put in its sections. Reload the page, then try again."
        )
    return dictated_texts(fields, inputs.sections, inputs.transcript, inputs.notes)


def _has_content(content: BoxContent | None) -> bool:
    """Whether a box prints: the test ``fill_template`` makes (a non-empty list, or a non-empty string)."""
    return bool(content)


def apply_layout(layout: list[LayoutNode], texts: dict[str, BoxContent], gaps: list[Gap]) -> list[LayoutNode]:
    """The template's layout as the file will have it: ``texts`` are the boxes' contents (what ``fill_template`` is
    given, gap markers included, so a gap counts as filled), ``gaps`` the document's.

    The rule that keeps the page equal to the file, written once, here, and the same as ``fill_template`` (documents/
    uploaded_templates.py) applies: a paragraph is dropped when **every** box in it is empty, whatever other text it
    holds ("For the {party}: {name}" goes when both are empty); a paragraph with some boxes empty keeps its text and
    prints the others; a paragraph with no box is always kept. A box with no text in ``texts`` is empty. A table
    is kept, its cells losing such paragraphs as a cell does in the file. When there are gaps the first node is the
    ``notice`` line (D10). Nodes are not changed (they are shared, read-only); changed ones are copies."""
    nodes = [node for node in (_applied(node, texts) for node in layout) if node is not None]
    if gaps:
        notice = LayoutNode(id="notice", kind="notice", runs=[LayoutRun(text=DRAFT_NOTICE)])
        nodes.insert(0, notice)
    return nodes


def _applied(node: LayoutNode, texts: dict[str, BoxContent]) -> LayoutNode | None:
    if node.rows is not None:
        rows = [
            [[n for n in (_applied(inner, texts) for inner in cell) if n is not None] for cell in row]
            for row in node.rows
        ]
        return node.model_copy(update={"rows": rows})
    boxes = [run.box for run in node.runs if run.box is not None]
    if boxes and not any(_has_content(texts.get(tag)) for tag in boxes):
        return None
    return node


def _block_kind(field: TemplateField, copy: TemplateField | None) -> BlockKind:
    if field.type not in NOT_ASKED or copy is not None:
        return "question"
    if field.type == "dictated":
        return "dictated"
    if field.type == "written":
        return "written"
    if field.type == "from_list":
        return "from_list"
    return "same_as"


def _depends_on(field: TemplateField, by_tag: dict[str, TemplateField]) -> str | None:
    """The label of the question a box BenchNotes fills depends on (a written rule's, the from-list's, the same-as's)."""
    if field.type == "written":
        rule = next((r for r in field.rules or [] if r.field), None)
        tag = rule.field if rule else None
    elif field.type == "from_list":
        tag = field.question
    elif field.type == "same_as":
        tag = field.same_as
    else:
        return None
    question = by_tag.get(tag or "")
    return question.label if question else None


def build_document(
    template: TemplateVersion,
    inputs: DecisionInputs,
    lists: dict[str, ContentList],
    jurisdiction_name: str,
    judge_name: str,
    *,
    edits: dict[str, list[Paragraph]] | None = None,
    quotes: list[Quote] | None = None,
    inline: dict[str, frozenset[str]] | None = None,
    state: DecisionState = "none",
    version: int | None = None,
    saved_at: str | None = None,
    issued_at: str | None = None,
    version_number: int | None = None,
    today: date | None = None,
    with_layout: bool = True,
) -> DecisionDocument:
    """The decision document (see ``build``)."""
    return build(
        template,
        inputs,
        lists,
        jurisdiction_name,
        judge_name,
        edits=edits,
        quotes=quotes,
        inline=inline,
        state=state,
        version=version,
        saved_at=saved_at,
        issued_at=issued_at,
        version_number=version_number,
        today=today,
        with_layout=with_layout,
    ).document


def build(
    template: TemplateVersion,
    inputs: DecisionInputs,
    lists: dict[str, ContentList],
    jurisdiction_name: str,
    judge_name: str,
    *,
    edits: dict[str, list[Paragraph]] | None = None,
    quotes: list[Quote] | None = None,
    inline: dict[str, frozenset[str]] | None = None,
    state: DecisionState = "none",
    version: int | None = None,
    saved_at: str | None = None,
    issued_at: str | None = None,
    version_number: int | None = None,
    today: date | None = None,
    with_layout: bool = True,
) -> Built:
    """The ``DecisionDocument`` of ``template`` filled from ``inputs`` and the texts of its boxes.

    ``template`` must carry its file (``content``); ``lists`` are the jurisdiction's content lists by id (only read for
    a template with content-list questions); ``edits`` (the stored decision's paragraph edits by box tag, only for
    boxes that can be edited), ``quotes`` and the stored state are the stored decision's and are passed through as
    given (``source_changed`` is the stored decision's to set). Each quote prints as one paragraph under its box's own
    paragraphs, in the order quoted (``Built.extras``), unless the judge's edit of that box already holds it
    (``inline``: box tag to the ids of the quotes inside its edit, DA-15). A quote never changes a box's state: a
    dictated box with no words is still a gap, with the quote under its marker. Raises ``InputsRefused`` for a value whose tag is no
    field of the template (a client bug) and for dictation sections that do not fit the template; ``TemplateFileError``
    and ``LayoutTooLarge`` (``template_layout``) for a file that cannot be shown.

    A required answer missing, an answer that does not fit (kind ``invalid``: its value is left out of the texts) and a
    dictated box with no words are gaps, never errors.

    ``with_layout`` false leaves ``layout`` empty (the file is made from the blocks and never reads it, and a template
    over the layout's size limit, which cannot be shown, can still be downloaded)."""
    if template.content is None:
        raise ValueError("The template has no file.")
    fields = modernise(template.fields)
    by_tag = {f.tag: f for f in fields}
    dictated = dictated_of(fields, inputs)
    kept, missing, problems = check_values_detailed(fields, inputs.values, lists)
    if unknown := [p for p in problems if p.kind == "unknown"]:
        raise InputsRefused(
            VALUES_INVALID, "The hearing details do not fit the template.", [p.message for p in unknown]
        )
    now = datetime.now(UTC)
    texts = box_text(
        fields,
        kept,
        FillContext(
            jurisdiction_name=jurisdiction_name,
            year=(today or now.date()).year,
            dictated_texts=dictated,
            lists=lists,
            judge_name=judge_name,
            today=today or now.date(),
        ),
    )
    derived = {
        tag: paragraphs_of(texts[tag]) if _has_content(texts.get(tag)) else [] for tag in (edits or {}) if tag in by_tag
    }
    edited = _apply_edits(texts, fields, by_tag, edits or {})

    invalid = {p.tag: p for p in problems if p.kind == "invalid"}
    missing_tags = {f.tag for f in missing}
    section_index = {f.tag: i for i, f in enumerate(dictation_sections(fields))}
    placed = _placed(list(quotes or []), fields)
    extras: dict[str, list[Paragraph]] = {}
    blocks: dict[str, Block] = {}
    gaps: list[Gap] = []
    final: dict[str, BoxContent] = {}
    benchnotes_filled: list[str] = []
    required = done = 0
    for f in fields:
        copy = asked_copy(f, by_tag) if f.type == "same_as" else None
        block, gap = _block(f, copy, fields, by_tag, lists, texts, invalid, missing_tags, section_index, edited)
        blocks[f.tag] = block
        if gap is not None:
            gaps.append(gap)
        if block.state in ("gap", "empty_dictated"):
            final[f.tag] = block.paragraphs[0].text
        elif f.tag in texts:
            final[f.tag] = texts[f.tag]
        shown = [q for q in placed.get(f.tag, []) if q.id not in (inline or {}).get(f.tag, frozenset())]
        if shown:
            extras[f.tag] = [Paragraph(text=quote_text(q)) for q in shown]
            block = block.model_copy(update={"paragraphs": [*block.paragraphs, *extras[f.tag]]})
            blocks[f.tag] = block
            final[f.tag] = [p.to_box_paragraph() for p in block.paragraphs]
        # DA-14: the required questions (a Same as copy is never required) and every dictated box.
        if (block.kind == "question" and f.type not in NOT_ASKED and f.required) or block.kind == "dictated":
            required += 1
            done += block.state == "filled"
        if block.kind in ("written", "from_list", "same_as") and block.state == "filled":
            benchnotes_filled.append(f.label)

    # The Word file needs no layout (decision-4): a template too large to show can still be downloaded.
    layout = apply_layout(layout_of(template.content), final, gaps) if with_layout else []
    document = DecisionDocument(
        template=TemplateInfo(
            id=str(template.id), name=template.name, revision=template.revision, version_number=version_number
        ),
        layout=layout,
        blocks=blocks,
        quotes=list(quotes or []),
        gaps=gaps,
        benchnotes_filled=benchnotes_filled,
        incomplete=bool(gaps),
        notice=DRAFT_NOTICE if gaps else None,
        state=state,
        version=version,
        saved_at=saved_at,
        issued_at=issued_at,
        progress=Progress(done=done, total=required),
    )
    quoted = {tag: [q.id for q in found] for tag, found in placed.items()}
    return Built(document=document, texts=final, derived=derived, extras=extras, quoted=quoted)


def _apply_edits(
    texts: dict[str, BoxContent],
    fields: list[TemplateField],
    by_tag: dict[str, TemplateField],
    edits: dict[str, list[Paragraph]],
) -> set[str]:
    """The judge's edited paragraphs replace what the box would print (DA-10): only boxes that can be edited, only
    tags of the template. An edit with no words empties the box. Returns the tags edited."""
    editable = {
        f.tag for f in fields if _block_kind(f, asked_copy(f, by_tag) if f.type == "same_as" else None) in _EDITABLE
    }
    edited: set[str] = set()
    for tag, paragraphs in edits.items():
        if tag not in editable:
            continue
        edited.add(tag)
        if any(p.text.strip() for p in paragraphs):
            texts[tag] = [p.to_box_paragraph() for p in paragraphs]
        else:
            texts.pop(tag, None)
    return edited


def _block(
    field: TemplateField,
    copy: TemplateField | None,
    fields: list[TemplateField],
    by_tag: dict[str, TemplateField],
    lists: dict[str, ContentList],
    texts: dict[str, BoxContent],
    invalid: dict[str, ValueProblem],
    missing_tags: set[str],
    section_index: dict[str, int],
    edited: set[str],
) -> tuple[Block, Gap | None]:
    kind = _block_kind(field, copy)
    tag, label = field.tag, field.label
    if kind == "question":
        source = Source(kind="details", text=label)
    elif kind == "dictated":
        source = Source(kind="notes", text=label, section_index=section_index.get(tag, 0))
    else:
        source = Source(kind="benchnotes", text=source_text(field, fields, lists))
    content = texts.get(tag)
    gap: Gap | None = None
    state: BlockState
    paragraphs: list[Paragraph]
    if tag in invalid and kind == "question":
        gap = Gap(tag=tag, label=label, kind="invalid", message=invalid[tag].message)
        state = "gap"
    elif tag in missing_tags:
        gap = Gap(tag=tag, label=label, kind="question")
        state = "gap"
    elif _has_content(content):
        state = "filled"
    elif kind == "dictated":
        gap = Gap(tag=tag, label=label, kind="dictated")
        state = "empty_dictated"
    else:
        state = "empty_optional"
    if gap is not None:
        paragraphs = [Paragraph(text=marker_of(label, "dictated" if kind == "dictated" else "question"))]
    elif content is not None and state == "filled":
        paragraphs = paragraphs_of(content)
    else:
        paragraphs = []
    block = Block(
        tag=tag,
        label=label,
        kind=kind,
        source=source,
        depends_on=_depends_on(field, by_tag) if kind in ("written", "from_list", "same_as") else None,
        state=state,
        paragraphs=paragraphs,
        editable=kind in _EDITABLE,
        edited=tag in edited,
    )
    return block, gap

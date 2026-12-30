"""The shapes a judge's decision is built from (DIAAT-547, DIAAT-562, DIAAT-539, spec section 2.2).

This module holds the template's *layout*: the .docx body read before it is filled, as ordered nodes that say where
each fill-in box sits (``template_layout.layout_of``), and the document built from it (``decision-3``): one ``Block`` per
box with where its text comes from (``Source``), what prints (``Paragraph``, the shape of ``BoxParagraph``), the
``Gap`` list, ``Quote`` (the type only: stored by ``decision-8``), ``DecisionDocument`` and the request, ``DecisionInputs``.

The wire shape is the contract with the web app (``lib/decision/types.ts``): a key that has no value is left out of the
JSON, not sent as null, so ``{"text": "Hello"}`` is a whole text run. Both models do that themselves, wherever they are
nested, so a route need not remember ``response_model_exclude_none`` (which would also drop the ``null`` that other
parts of the contract mean, such as ``version: null``).
"""

from __future__ import annotations

from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from transcribe_api.documents.word_document import BoxParagraph, BoxRun

# ``list`` is a field of LayoutNode (the wire name), which hides the builtin inside the class body.
_List = list

# The sentence the page shows beside a node of kind "unsupported" (an image or drawing in the Word file). The node's own
# text is "(image)"; this is what the screen says about it.
UNSUPPORTED_PART_MESSAGE = "This part of the Word file isn't shown here. It is in the download."
UNSUPPORTED_PART_TEXT = "(image)"

LayoutKind = Literal["paragraph", "heading", "table", "notice", "unsupported"]
LayoutAlign = Literal["left", "center", "right", "justify"]


def _without_none(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if value is not None}


class LayoutRun(BaseModel):
    """A piece of a paragraph: either the template's own text with its formatting, or the place of a fill-in box.

    ``{"text": "Case number: ", "bold": true}`` or ``{"box": "Reference"}`` (the box's key, the same
    ``uploaded_templates._control_key`` gives ``fill_template``). Exactly one of ``text`` and ``box`` is set; the
    formatting keys are present only when on.
    """

    model_config = ConfigDict(frozen=True)

    text: str | None = None
    box: str | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None

    @model_validator(mode="after")
    def _text_or_box(self) -> Self:
        if (self.text is None) == (self.box is None):
            raise ValueError("A run holds text or a box, not both and not neither.")
        if self.box is not None and (self.bold or self.italic or self.underline):
            raise ValueError("A box has no formatting of its own.")
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        return _without_none(handler(self))


class LayoutList(BaseModel):
    """A paragraph that is an item of a Word list. The number is not worked out (the download is authoritative, D10)."""

    model_config = ConfigDict(frozen=True)

    level: int = 0


class LayoutNode(BaseModel):
    """One part of the template body, in document order.

    ``id`` is ``n<index>`` for the body's nodes, in document order, and ``n<i>.r<row>.c<col>.p<k>`` for what is inside a
    table's cell (``p<k>`` is the position among the cell's nodes; a table inside a cell goes on the same way). The ids
    are stable for a given file and mean nothing else: a stored edit is keyed by the box's tag.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    kind: LayoutKind
    level: int | None = None  # headings: 1 to 9
    align: LayoutAlign | None = None
    list: LayoutList | None = None
    runs: _List[LayoutRun] = []
    # Tables only: rows of cells, each cell a list of nodes. ``header_rows`` is how many leading rows Word marks as
    # header rows (zero for a table used for layout).
    rows: _List[_List[_List[LayoutNode]]] | None = None
    header_rows: int | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        return _without_none(handler(self))

    @property
    def text(self) -> str:
        """The node's own text with each box as ``{box}`` (for tests and logs; a table has none of its own)."""
        return "".join(run.text if run.text is not None else "{" + (run.box or "") + "}" for run in self.runs)


# --- the document ---------------------------------------------------------------------------------------------------

# The line a draft with gaps begins with (D10; the wording is the product owner's: TODO(product owner)). The dash is
# U+2013. It is the first layout node, kind "notice", and the document's ``notice``.
DRAFT_NOTICE = "DRAFT \u2013 incomplete"

BlockKind = Literal["question", "dictated", "written", "from_list", "same_as"]
BlockState = Literal["filled", "gap", "empty_optional", "empty_dictated"]
SourceKind = Literal["details", "notes", "benchnotes"]
GapKind = Literal["question", "invalid", "dictated"]
DecisionState = Literal["none", "draft", "ready", "issued"]


class Source(BaseModel):
    """Where a block's text comes from: ``details`` (the judge's answer to the question ``text``), ``notes`` (what was
    dictated for the box ``text``; ``section_index`` is its place among the dictated boxes, for its colour) or
    ``benchnotes`` (``text`` says in a few words what BenchNotes writes there, ``uploaded_templates.source_text``)."""

    model_config = ConfigDict(frozen=True)

    kind: SourceKind
    text: str
    section_index: int | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        return _without_none(handler(self))


class ParagraphRun(BaseModel):
    """Part of a paragraph with its own bold and italic (``BoxRun``)."""

    model_config = ConfigDict(frozen=True)

    text: str
    bold: bool | None = None
    italic: bool | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        return _without_none(handler(self))


class Paragraph(BaseModel):
    """One printed paragraph of a block: the shape of ``BoxParagraph`` (the live renderer's), so what the page shows and
    what the file writes are one thing. ``label`` ("(a)", "\u2022") is printed before the text; the formatting keys are
    present only when on. (``BoxRun`` has no underline; only a layout run, which is the template's own text, can.)"""

    model_config = ConfigDict(frozen=True)

    text: str
    label: str | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    left_indent_pt: float | None = None
    runs: _List[ParagraphRun] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        return _without_none(handler(self))

    @classmethod
    def of(cls, paragraph: BoxParagraph) -> Paragraph:
        return cls(
            text=paragraph.text,
            label=paragraph.label,
            bold=paragraph.bold or None,
            italic=paragraph.italic or None,
            underline=paragraph.underline or None,
            left_indent_pt=paragraph.left_indent_pt,
            runs=[ParagraphRun(text=r.text, bold=r.bold or None, italic=r.italic or None) for r in paragraph.runs]
            or None,
        )

    def to_box_paragraph(self) -> BoxParagraph:
        return BoxParagraph(
            text=self.text,
            label=self.label,
            bold=bool(self.bold),
            italic=bool(self.italic),
            underline=bool(self.underline),
            left_indent_pt=self.left_indent_pt,
            runs=tuple(BoxRun(text=r.text, bold=bool(r.bold), italic=bool(r.italic)) for r in self.runs or []),
        )

    @property
    def shown_text(self) -> str:
        return f"{self.label} {self.text}" if self.label else self.text


class Block(BaseModel):
    """One fill-in box of the template as the decision shows it.

    ``kind`` is ``question`` for a box the judge answers (a Same as box that repeats a question is one, ``asked_copy``).
    ``paragraphs`` is what prints, a gap's marker included. ``editable`` is true for dictated, written, from-a-list and
    same-as boxes (DA-10); ``edited`` and ``source_changed`` are the stored decision's (``decision-6``), false here."""

    model_config = ConfigDict(frozen=True)

    tag: str
    label: str
    kind: BlockKind
    source: Source
    # The label of the question a written, from-a-list or same-as box depends on ("filled when ... is answered").
    depends_on: str | None = None
    state: BlockState
    paragraphs: _List[Paragraph] = []
    editable: bool = False
    edited: bool = False
    source_changed: bool = False

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        return _without_none(handler(self))


class Gap(BaseModel):
    """What is missing, for the checklist: ``question`` (a required answer), ``invalid`` (an answer that does not fit,
    ``message`` says how) or ``dictated`` (a dictated box with no words)."""

    model_config = ConfigDict(frozen=True)

    tag: str
    label: str
    kind: GapKind
    message: str | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        return _without_none(handler(self))


class Quote(BaseModel):
    """A passage of the recording quoted in the decision. The type only: ``decision-8`` stores and fills them."""

    model_config = ConfigDict(frozen=True)

    id: str
    recording_id: str
    day: str | None = None
    segment_id: str
    start_time: float
    speaker: str
    text: str
    section_tag: str
    unconfirmed_words: bool = False
    segment_present: bool = True


class TemplateInfo(BaseModel):
    """ "Built from <name> (version n)" (DIAAT-539): ``revision`` is what the decision was started with (DIAAT-339),
    ``version_number`` the history's number of it, null when it has none."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    revision: str
    version_number: int | None = None


class Progress(BaseModel):
    """DA-14: (required questions answered + dictated boxes with words) of (all required questions + all dictated boxes)."""

    model_config = ConfigDict(frozen=True)

    done: int
    total: int


class DocumentView(BaseModel):
    """Present only when an older version is being viewed (read only): which one, and whether it is the current one."""

    model_config = ConfigDict(frozen=True)

    version: int
    current: bool


class DecisionDocument(BaseModel):
    """The decision as the page draws it (spec 2.2). Built by ``decision_preview.build_document``; JSON, never HTML (DA-2).

    ``null`` means something here (``version``, ``saved_at``, ``issued_at``, ``notice``, ``template.version_number``) and
    is sent; only ``view`` (``decision-7``) is left out when it is not set."""

    model_config = ConfigDict(frozen=True)

    template: TemplateInfo
    layout: _List[LayoutNode]
    blocks: dict[str, Block]
    quotes: _List[Quote] = []
    gaps: _List[Gap] = []
    # The labels of the boxes BenchNotes filled with something ("BenchNotes filled n boxes (...)").
    benchnotes_filled: _List[str] = []
    incomplete: bool = False
    notice: str | None = None
    state: DecisionState = "none"
    # The concurrency token of a stored decision (its ``revision``: it changes on every write); null for a preview.
    version: int | None = None
    saved_at: str | None = None
    issued_at: str | None = None
    # Whether a version of the stored decision was issued (DIAAT-542): true while issued, and still true after a reopen
    # (the issued version is kept), so deleting the hearing warns that an issued decision goes too. False for a preview.
    has_issued_version: bool = False
    progress: Progress = Progress(done=0, total=0)
    view: DocumentView | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if data.get("view") is None:
            data.pop("view", None)
        return data


# --- the request --------------------------------------------------------------------------------------------------

MAX_VALUES = 500
# The judge's notes (HTML) in one decision: the submission's limit.
MAX_NOTES_CHARS = 200_000


class DecisionInputs(BaseModel):
    """What the preview is made from, as the judge's page holds it (the fields of the submission, same limits): nothing
    is stored. ``values`` are the answers by box tag; ``sections`` what was dictated for each dictated box and
    ``transcript`` all of it in order (they must agree, as at submission); ``notes`` the judge's typed notes (HTML),
    printed after the last dictated section. ``template_revision`` is the version the hearing started with
    (DIAAT-339); left out, the template as it is now."""

    model_config = ConfigDict(extra="forbid")

    template_id: UUID
    template_revision: str | None = Field(default=None, max_length=64)
    values: dict[str, str | bool | _List[str] | None] = Field(default_factory=dict, max_length=MAX_VALUES)
    sections: dict[str, _List[str]] | None = Field(default=None, max_length=MAX_VALUES)
    transcript: _List[str] = Field(default_factory=list)
    notes: str | None = Field(default=None, max_length=MAX_NOTES_CHARS)

    @field_validator("notes")
    @classmethod
    def _notes_are_trimmed(cls, notes: str | None) -> str | None:
        # As the submission does: notes with nothing in them are none.
        return (notes.strip() or None) if notes is not None else None


__all__ = [
    "DRAFT_NOTICE",
    "MAX_NOTES_CHARS",
    "MAX_VALUES",
    "UNSUPPORTED_PART_MESSAGE",
    "UNSUPPORTED_PART_TEXT",
    "Block",
    "BlockKind",
    "BlockState",
    "DecisionDocument",
    "DecisionInputs",
    "DecisionState",
    "DocumentView",
    "Gap",
    "GapKind",
    "LayoutAlign",
    "LayoutKind",
    "LayoutList",
    "LayoutNode",
    "LayoutRun",
    "Paragraph",
    "ParagraphRun",
    "Progress",
    "Quote",
    "Source",
    "SourceKind",
    "TemplateInfo",
]

"""Word templates uploaded in the admin area (DIAAT-344).

A jurisdiction's template is an ordinary Word document whose fill-in boxes are content
controls (``w:sdt``). Uploading it lists its boxes; the product team links each box to
a field (its type, whether it is required, its options) and judges then fill those
fields on the Hearing Details form. No code change or release is needed.

- A box is known by its tag (Word's internal name), else its title (alias); several
  boxes with the same tag are one field and are all filled with its value. The title
  is the field's starting label.
- Fields can only be the template's boxes: none can be added, and every box needs one.
- At least one box takes the dictated text. Each such box is a dictation section
  (DIAAT-416), named by its label: with several, the judge chooses the section they are
  dictating, and each box gets only its own section's dictation. The judge's typed
  notes follow the dictation in the last such box (in the admin's field order); with
  one box, or a page that sends no sections, everything goes in the first, as before.
- Questions the judge answers: Short text, Long text (a paragraph for each line), Date,
  Number, Yes/No, Choose one and Choose several. A choice's options are typed on the
  template, or are the items of one of the jurisdiction's content lists
  (documents/content_lists.py), which its Legal Text Manager keeps with no release.
  Several choices print in the order of the options or the list, whatever order they
  were chosen in.
- A choice can offer "Other" (DIAAT-526): the judge types their own answer when none of
  the options fits (a hearing location not on the list). What they type is the answer
  itself: Choose one's text, or one more entry in Choose several's, kept with the
  other choices and printed after them. A box printing a list's part prints it as the
  typed text stands for every part of its own answer (a long text part: its own
  paragraph).
- From a list: a box the judge is not asked for, printing a part of the items chosen in
  a question on a content list (the hearing type's wording, the legal frameworks'
  content...), in the list's order: short text and lines on one line, one per line or
  as (a), (b), (c); long text with its paragraphs, lists and bold kept, each item's
  under its heading if set. Text can go before it; with nothing chosen it prints its
  "when there is nothing to print" text, or the box and its line go.
- Text written here (DIAAT-411): paragraphs the admin writes, each printed always or
  only when a question has a given answer, in the admin's order, with its paragraphs,
  lists and bold kept (a rule 28 paragraph, say, only when the appellant did not
  attend). A paragraph
  can hold the judge's answers (DIAAT-412): ``{{Tag}}`` prints the answer to that
  question as its own box would, as plain text, and what BenchNotes knows:
  ``{{Judge}}``, ``{{Jurisdiction}}``, ``{{Year}}`` and ``{{Today}}`` (a question with
  that tag wins; ``{{BenchNotes.Year}}`` is always the built-in value). An empty answer
  prints nothing, and takes a comma next to it, so "{{RepName}}, Counsel" with no name
  is "Counsel".
- Fields saved before these types are read as them (modernise): "Existing capability"
  (Legal issues) is Choose several from the jurisdiction's legal frameworks (the list
  migration 0021 made of them), and "Filled by BenchNotes" is Text written here, or From
  a list for the legal framework text. A jurisdiction without that list is told so when
  the template is next saved (list_problems).
- A short text can start with the signed-in judge's name (DIAAT-340), as the IAC's
  decision form did for its first judge; the judge can change it. An upload proposes it for a box
  tagged for the first judge (Judge, JudgeName, Judge1...; not Judge2), and proposes a
  box named for a content list as its question, and one named for a list's part as
  printing it.
- A question the judge answers can be shown without its title (DIAAT-438): it is still
  asked and filled in as before, and screen readers still read its title.
- A box left empty (an optional field, a section with nothing dictated, nothing chosen
  from a list) is removed with its paragraph when every box in that paragraph is empty,
  so an unused party or panel member leaves no line behind.
- The document has no content controls (DIAAT-437): once the boxes are filled, each is
  taken out and its text and formatting stay, so the judge edits an ordinary document.

An upload is checked before anything reads it: a size cap, a zip within limits, and no
macros, ActiveX, embedded objects, imported chunks or external links other than
hyperlinks, whether a relationship or a field that fetches content (INCLUDEPICTURE...).
"""

from __future__ import annotations

import copy
import io
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from itertools import groupby
from pathlib import Path
from typing import Any, Literal, NamedTuple
from xml.etree import ElementTree

from docx import Document
from docx.oxml.ns import qn
from pydantic import BaseModel, ConfigDict, Field, field_validator

from transcribe_api.documents.content_lists import (
    LEGAL_FRAMEWORKS,
    TITLE,
    ContentList,
    Part,
    by_id,
    tag_key,
)
from transcribe_api.documents.lib.markdown_to_blocks import markdown_to_blocks
from transcribe_api.documents.lib.models import ContentBlock, Heading, Paragraph, TextRun
from transcribe_api.documents.word_document import BoxParagraph, BoxRun, WordDocument

# The upload ------------------------------------------------------------------------

MAX_TEMPLATE_BYTES = 2 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 30 * 1024 * 1024
MAX_ZIP_ENTRIES = 1000

_DOCX_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_HYPERLINK = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
_REJECTED_PARTS = re.compile(r"(vbaProject\.bin|vbaData\.xml|/activeX/|/embeddings/)", re.IGNORECASE)
_REL_TYPE_REJECTED = re.compile(r"/(aFChunk|oleObject|package|control|attachedTemplate)$")
_RELS_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_WORD_XML = re.compile(r"^word/.+\.xml$")
# Fields Word fills by fetching a file or address when it updates fields: the
# address is in the field's instruction, with no relationship to check.
_FETCHING_FIELDS = frozenset({"INCLUDEPICTURE", "INCLUDETEXT", "LINK", "DDE", "DDEAUTO", "IMPORT"})
_FIELD_NAME = re.compile(r"\s*([A-Za-z]+)")
_CT_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"


class TemplateFileError(ValueError):
    """The upload is not a Word template BenchNotes can use; the message says why, in
    plain words for the admin area."""


def check_template_file(data: bytes) -> None:
    """Refuse anything but a plain .docx within limits (TemplateFileError)."""
    if not data:
        raise TemplateFileError("The file is empty.")
    if len(data) > MAX_TEMPLATE_BYTES:
        raise TemplateFileError(f"The file is larger than {MAX_TEMPLATE_BYTES // (1024 * 1024)} MB.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        entries = archive.infolist()
    except (zipfile.BadZipFile, ValueError):
        raise TemplateFileError("This is not a Word document (.docx).") from None
    if len(entries) > MAX_ZIP_ENTRIES or sum(e.file_size for e in entries) > MAX_UNCOMPRESSED_BYTES:
        raise TemplateFileError("The document is too large once unpacked.")
    names = {e.filename for e in entries}
    if "[Content_Types].xml" not in names or "word/document.xml" not in names:
        raise TemplateFileError("This is not a Word document (.docx).")
    try:
        types = ElementTree.fromstring(archive.read("[Content_Types].xml"))
        overrides = {
            o.get("PartName", "").lstrip("/"): o.get("ContentType", "") for o in types.iter(f"{_CT_NS}Override")
        }
        if overrides.get("word/document.xml") != _DOCX_MAIN:
            raise TemplateFileError("Save the template as a Word document (.docx), not a macro-enabled or .dotx file.")
        if any(_REJECTED_PARTS.search(name) for name in names):
            raise TemplateFileError("The document contains macros, ActiveX controls or embedded objects.")
        for name in names:
            if not name.endswith(".rels"):
                continue
            for rel in ElementTree.fromstring(archive.read(name)).iter(f"{_RELS_NS}Relationship"):
                kind = rel.get("Type", "")
                if _REL_TYPE_REJECTED.search(kind):
                    raise TemplateFileError("The document contains embedded or linked content.")
                # An external hyperlink is only followed when clicked; a "cid:" target
                # (an image pasted from an email) is never fetched. Anything else (an
                # image or file on the web or a network share) Word would fetch.
                target = rel.get("Target", "")
                if rel.get("TargetMode") == "External" and kind != _HYPERLINK and not target.startswith("cid:"):
                    raise TemplateFileError("The document links to an external file.")
        for name in sorted(n for n in names if _WORD_XML.match(n)):
            for code in _field_codes(ElementTree.fromstring(archive.read(name))):
                field_name = _FIELD_NAME.match(code)
                if field_name and field_name.group(1).upper() in _FETCHING_FIELDS:
                    raise TemplateFileError(
                        f"The document has a {field_name.group(1).upper()} field, which fetches content from"
                        " elsewhere. Remove the field in Word (Alt+F9 shows field codes)."
                    )
    except (ElementTree.ParseError, zipfile.BadZipFile):
        raise TemplateFileError("The document is damaged.") from None


def _field_codes(root: ElementTree.Element) -> list[str]:
    """Every field's instruction in a part: a simple field's (w:fldSimple), and a complex
    field's, whose text can be split over many w:instrText runs between its begin and
    end (nested fields each have their own)."""
    codes: list[str] = []
    open_fields: list[list[str]] = []
    for element in root.iter():
        if element.tag == f"{_W_NS}fldSimple":
            codes.append(element.get(f"{_W_NS}instr", ""))
        elif element.tag == f"{_W_NS}fldChar":
            kind = element.get(f"{_W_NS}fldCharType")
            if kind == "begin":
                open_fields.append([])
            elif kind == "end" and open_fields:
                codes.append("".join(open_fields.pop()))
        elif element.tag == f"{_W_NS}instrText" and open_fields:
            open_fields[-1].append(element.text or "")
    codes.extend("".join(parts) for parts in open_fields)  # a field never ended
    return codes


# The boxes -------------------------------------------------------------------------

BoxKind = Literal["text", "dropdown", "date"]


@dataclass
class Box:
    """One field's worth of boxes: every content control with the same key."""

    key: str
    label: str
    kind: BoxKind
    options: list[str] = field(default_factory=list)
    count: int = 1

    def to_record(self) -> dict[str, Any]:
        return {"key": self.key, "label": self.label, "kind": self.kind, "options": self.options, "count": self.count}

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Box:
        return cls(**record)


def _val(element: Any, name: str) -> str | None:
    found = element.find(qn(f"w:{name}"))
    value = found.get(qn("w:val")) if found is not None else None
    return value.strip() if value and value.strip() else None


def _is_prompt(text: str) -> bool:
    """Word's "Choose an item." style entries are prompts, not options."""
    return text.lower().startswith("choose")


def _leaf_controls(doc: WordDocument) -> list[Any]:
    """Content controls to fill: not a building block (a page number, contents), not
    one that only groups others."""
    leaves = []
    for sdt in doc.iter_content_control_elements():
        props = sdt.find(qn("w:sdtPr"))
        if props is not None and (props.find(qn("w:docPartObj")) is not None):
            continue
        if sdt.xpath(".//*[local-name()='sdtContent']//*[local-name()='sdt']"):
            continue
        leaves.append(sdt)
    return leaves


def _control_key(sdt: Any) -> str | None:
    props = sdt.find(qn("w:sdtPr"))
    if props is None:
        return None
    return _val(props, "tag") or _val(props, "alias")


def _shown_text(sdt: Any) -> str:
    text = "".join(sdt.xpath(".//*[local-name()='t']/text()")).strip()
    return text[:40] or "an empty box"


_TABLE_PARTS = frozenset({qn("w:tbl"), qn("w:tr"), qn("w:tc")})


def _unfillable(sdt: Any) -> str | None:
    """Why BenchNotes cannot fill a box, or None. It writes the value into the box's
    paragraphs or runs (WordDocument.set_content_control_text): a box around a table,
    row or cell, or with neither, would keep its placeholder."""
    content = sdt.find(qn("w:sdtContent"))
    children = {child.tag for child in content} if content is not None else set()
    if children & _TABLE_PARTS:
        return "holds a table, row or cell, which BenchNotes cannot fill. Put the box inside the cell instead."
    if not children & {qn("w:p"), qn("w:r")}:
        return "has no text for BenchNotes to replace. Type placeholder text in it in Word."
    return None


def find_boxes(data: bytes) -> list[Box]:
    """The template's fields, in document order (TemplateFileError when a box cannot
    be used). Call check_template_file first."""
    try:
        doc = WordDocument(document=Document(io.BytesIO(data)))
    except Exception:
        raise TemplateFileError("The document could not be read.") from None
    boxes: dict[str, Box] = {}
    for sdt in _leaf_controls(doc):
        props = sdt.find(qn("w:sdtPr"))
        key = _control_key(sdt)
        if key is None:
            raise TemplateFileError(
                f"A fill-in box has no tag or title (it shows “{_shown_text(sdt)}”). Give it a tag in Word."
            )
        if props.find(qn("w:picture")) is not None or props.find(qn("w14:checkbox")) is not None:
            raise TemplateFileError(f"The box “{key}” is a picture or tick box, which BenchNotes cannot fill yet.")
        unfillable = _unfillable(sdt)
        if unfillable:
            raise TemplateFileError(f"The box “{key}” {unfillable}")
        kind: BoxKind = "text"
        options: list[str] = []
        choices = props.find(qn("w:dropDownList"))
        if choices is None:
            choices = props.find(qn("w:comboBox"))
        if choices is not None:
            kind = "dropdown"
            for item in choices.findall(qn("w:listItem")):
                text = (item.get(qn("w:displayText")) or item.get(qn("w:value")) or "").strip()
                if text and not _is_prompt(text) and text not in options:
                    options.append(text)
        elif props.find(qn("w:date")) is not None:
            kind = "date"
        if key in boxes:
            box = boxes[key]
            if box.kind != kind:
                raise TemplateFileError(f"The box “{key}” is used as both a {box.kind} and a {kind} box.")
            box.count += 1
            continue
        boxes[key] = Box(key=key, label=_val(props, "alias") or key, kind=kind, options=options)
    if not boxes:
        raise TemplateFileError("The document has no fill-in boxes (content controls).")
    return list(boxes.values())


# The fields ------------------------------------------------------------------------

FieldType = Literal[
    "text",
    "long_text",
    "date",
    "number",
    "yes_no",
    "dropdown",
    "multi_select",
    "written",
    "from_list",
    "dictated",
    # Same as another box: prints what that box prints, wherever else the template needs
    # it under another tag (a name appearing in several places). One repeating a question
    # is on the judge's form too, starting with that question's answer (asked_copy).
    "same_as",
    # Before content lists: read, and saved as the types above (modernise).
    "legal_issues",
    "benchnotes",
]
FIELD_TYPES: tuple[str, ...] = FieldType.__args__  # type: ignore[attr-defined]
# Choose one (dropdown) and Choose several (multi_select): options typed on the
# template, or the items of one of the jurisdiction's content lists.
LIST_TYPES = ("dropdown", "multi_select")
# The longest typed option (DIAAT-525): room for standard wording, such as the IAC's
# fee award options. Checked with the other problems (field_problems), so the admin is
# told which question and option, and an upload whose Word dropdown has a longer one is
# kept as a draft to fix.
MAX_OPTION_LENGTH = 400
# Not asked of the judge: BenchNotes fills them.
NOT_ASKED = ("written", "from_list", "dictated", "same_as", "benchnotes")
BenchNotesSource = Literal["jurisdiction", "year", "legal_framework", "answer_text"]
# The questions text can depend on (DIAAT-411): those with set answers.
ANSWER_TYPES = ("dropdown", "multi_select", "yes_no")
YES_NO_ANSWERS = ("yes", "no")
# What a text field's answer starts as on the judge's form (DIAAT-340).
Prefill = Literal["judge_name"]
# How several things print in one box: on one line, comma-separated; one per line; or
# as a list, (a), (b), (c).
PrintAs = Literal["comma", "lines", "letters"]
# The kind of setting that fixes a problem (ProblemItem): the web focuses that control.
ProblemSetting = Literal["field", "label", "options", "list", "question", "same_as", "rule", "dictated", "other"]
# Values BenchNotes knows, for written text: the signed-in judge's name, the
# jurisdiction's name, and the year and date the document is made (not the hearing's).
BUILT_IN_VALUES = ("Judge", "Jurisdiction", "Year", "Today")
# {{BenchNotes.Year}} is always the built-in value, even with a question tagged "Year"
# (which {{Year}} prints): what an old "Filled by BenchNotes" box becomes then.
BUILT_IN_PREFIX = "BenchNotes."


def built_in_value_name(name: str) -> str | None:
    """The built-in value ``{{name}}`` can stand for, if any."""
    bare = name.removeprefix(BUILT_IN_PREFIX)
    return bare if bare in BUILT_IN_VALUES else None


class AnswerRule(BaseModel):
    """A paragraph of written text (DIAAT-411): ``text`` (Markdown), printed always, or
    only when the question ``field`` (a tag of the same template) has the answer
    ``answer``: one of its options (an item's id for a list), or "yes" or "no"."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # Empty: printed always.
    field: str = Field(default="", max_length=200)
    # An option's text, or a list item's id, "yes" or "no".
    answer: str = Field(default="", max_length=MAX_OPTION_LENGTH)
    text: str = Field(default="", max_length=10000)


class TemplateField(BaseModel):
    """What fills one box: as stored with the template and edited in the admin area."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    tag: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=200)
    type: FieldType = "text"
    required: bool = True
    options: list[str] = Field(default_factory=list, max_length=200)
    source: BenchNotesSource | None = None
    # Printed when a box that prints a list's items has nothing to print (DIAAT-415).
    empty_text: str | None = Field(default=None, max_length=2000)
    # Filled in on the judge's form before they answer: they can change it (DIAAT-340).
    prefill: Prefill | None = None
    # A written text box's paragraphs, in the order printed (DIAAT-411).
    rules: list[AnswerRule] | None = Field(default=None, max_length=50)
    # The judge's form shows the question without its title (DIAAT-438).
    hide_label: bool = False
    # Choose one or Choose several also offers "Other", for the judge's own text (DIAAT-526).
    other: bool = False
    # Content lists. A Choose one or Choose several question takes its options from the
    # jurisdiction's list ``content_list``; a From a list box prints the items chosen in the
    # question ``question``. Either prints ``part`` of them (an item's title, by default),
    # as ``print_as`` says, with ``heading`` (the title or a short text part) in bold
    # above each item's long text, and ``text_before`` before all of it.
    content_list: str | None = Field(default=None, max_length=64)
    question: str | None = Field(default=None, max_length=200)
    part: str | None = Field(default=None, max_length=64)
    print_as: PrintAs | None = None
    heading: str | None = Field(default=None, max_length=64)
    text_before: str | None = Field(default=None, max_length=2000)
    # A From a list box: the items chosen in every question on its question's list, not
    # in its own question only. What a legal framework box from before content lists
    # printed: the frameworks chosen in each of the template's Legal issues questions.
    every_question: bool = False
    # A Same as another box box: the tag of the box whose printed content it repeats.
    same_as: str | None = Field(default=None, max_length=200)
    # The headed section of the judge's form the question is in. None: the default group
    # (shown as "Questions"). Groups exist only as this value on the fields; their order is
    # that of first appearance in the template's fields.
    group: str | None = Field(default=None, max_length=64)

    def stored(self) -> dict[str, Any]:
        """As kept with the template: the settings added since the first release only when
        set, so pods from before them (extra="forbid") still read every template that does
        not use them, and its revision (DIAAT-339) stays the same."""
        optional = (
            "empty_text",
            "prefill",
            "rules",
            "content_list",
            "question",
            "part",
            "print_as",
            "heading",
            "text_before",
            "same_as",
            "group",
        )
        unset = {name for name in optional if getattr(self, name) is None}
        unset |= {name for name in ("hide_label", "every_question", "other") if not getattr(self, name)}
        return self.model_dump(exclude=unset)

    @field_validator("group")
    @classmethod
    def _blank_group_is_none(cls, group: str | None) -> str | None:
        return group or None

    @field_validator("options")
    @classmethod
    def _clean_options(cls, options: list[str]) -> list[str]:
        cleaned = [o.strip() for o in options]
        if any(not o for o in cleaned):
            msg = "Each option must have some text."
            raise ValueError(msg)
        return cleaned


def modernise(fields: list[TemplateField]) -> list[TemplateField]:
    """Fields saved before content lists, as the types that replace theirs, printing the
    same document: "Existing capability" (legal_issues) is Choose several from the list
    of legal frameworks; "Filled by BenchNotes" is written text ({{Jurisdiction}},
    {{Year}}, or its rules), or, for the legal framework text, From a list (their
    Content) of the template's first legal issues question."""
    first_issues = next((f.tag for f in fields if f.type == "legal_issues"), None)
    asked = {f.tag for f in fields if f.type not in NOT_ASKED}
    modern: list[TemplateField] = []
    for f in fields:
        if f.type == "legal_issues":
            f = f.model_copy(update={"type": "multi_select", "content_list": LEGAL_FRAMEWORKS, "options": []})
        elif f.type == "benchnotes":
            update: dict[str, Any] = {"source": None, "required": False}
            if f.source == "legal_framework":
                update |= {
                    "type": "from_list",
                    "question": first_issues or "",
                    "part": "content",
                    "every_question": True,
                }
            elif f.source in ("jurisdiction", "year"):
                value = "Jurisdiction" if f.source == "jurisdiction" else "Year"
                if value in asked:  # {{Year}} would print that question's answer
                    value = BUILT_IN_PREFIX + value
                update |= {"type": "written", "rules": [AnswerRule(text=f"{{{{{value}}}}}")], "empty_text": None}
            else:
                update |= {"type": "written", "empty_text": None}
            f = f.model_copy(update=update)
        modern.append(f)
    return modern


def _proposed_type(box: Box) -> FieldType:
    key = re.sub(r"[^a-z]", "", box.key.lower())
    if box.kind == "dropdown":
        return "dropdown"
    if box.kind == "date":
        return "date"
    if any(word in key for word in ("judgmenttext", "judgementtext", "transcript", "dictat")):
        return "dictated"
    return "text"


# Written text for a box named for what BenchNotes knows.
_KNOWN_BOXES = {
    "jurisdiction": "Jurisdiction",
    "year": "Year",
    "yearofpublication": "Year",
    "publicationyear": "Year",
}
# A box named for the legal issues chosen asks for them, from the jurisdiction's legal
# frameworks, where it has them as a list (migration 0021).
_LEGAL_ISSUES_BOXES = ("legalissues", "legalissue")
# A box for the first judge's name (DIAAT-438): not "Judge2" (another panel member).
_FIRST_JUDGE = re.compile(r"(nameof)?judge(s|1|one)?(name)?")


def propose_field(box: Box, lists: list[ContentList] | None = None) -> TemplateField:
    """A box's starting field: its title as the label, a type from what Word says it is
    (or its tag), its options; a box for the judge's name starts with the signed-in
    judge's; one named for a content list asks for its items (a Word dropdown too, its
    own options kept only when no list matches), and a text box named for a part of a
    list prints it (link_lists). The admin changes any of it."""
    kind = _proposed_type(box)
    key = tag_key(box.key)
    base = {"tag": box.key, "label": box.label[:200]}
    if kind == "text":
        if key in _KNOWN_BOXES:
            text = f"{{{{{_KNOWN_BOXES[key]}}}}}"
            return TemplateField(**base, type="written", required=False, rules=[AnswerRule(text=text)])
        # A part's tag first: the IAC's LegalFramework box prints the frameworks' content,
        # though its name is the list's too.
        printed = _part_tagged(key, lists or [])
        if printed is not None:
            lst, part = printed
            return TemplateField(
                **base,
                type="from_list",
                required=False,
                question="",
                part=part.id,
                print_as="letters" if part.kind == "lines" else None,
                # The list it prints from, until it is linked to its question (link_lists).
                content_list=lst.id,
            )
    if kind in ("text", "dropdown"):
        # A Word dropdown named for a list asks for its items too, not the options typed
        # into it: a box printing their wording then prints what the judge chose there.
        found = _list_named(key, lists or [])
        if found is not None:
            several = found.id == LEGAL_FRAMEWORKS
            return TemplateField(**base, type="multi_select" if several else "dropdown", content_list=found.id)
    first_judge = kind == "text" and _FIRST_JUDGE.fullmatch(re.sub(r"[^a-z0-9]", "", box.key.lower()))
    return TemplateField(
        **base,
        type=kind,
        required=kind not in NOT_ASKED,
        options=box.options if kind in LIST_TYPES else [],
        prefill="judge_name" if first_judge else None,
    )


def _list_named(key: str, lists: list[ContentList]) -> ContentList | None:
    for lst in lists:
        name = tag_key(lst.name)
        if key in (name, name.removesuffix("s")) or (lst.id == LEGAL_FRAMEWORKS and key in _LEGAL_ISSUES_BOXES):
            return lst
    return None


# Other tags templates have used for a part of the legal frameworks' list (migration
# 0021): their text was also tagged LegalFrameworkContent or Legal_Framework_Text.
_PART_ALIASES = {(LEGAL_FRAMEWORKS, "content"): ("legalframeworkcontent", "legalframeworktext")}


def _part_tagged(key: str, lists: list[ContentList]) -> tuple[ContentList, Part] | None:
    for lst in lists:
        for part in lst.parts:
            if key == tag_key(part.tag) or key in _PART_ALIASES.get((lst.id, part.id), ()):
                return lst, part
    return None


def link_lists(fields: list[TemplateField]) -> list[TemplateField]:
    """An upload's proposed From a list boxes, each linked to the template's question on
    its list: its only one; else, with none, the first such box becomes the question
    itself (Choose one, or several for legal frameworks, printing its part), as the IAC's
    HearingTitle box both asks for the hearing type and prints its title. With several
    questions on the list, the admin chooses."""
    linked = list(fields)
    for list_id in dict.fromkeys(f.content_list for f in fields if f.type == "from_list" and f.content_list):
        questions = [f.tag for f in linked if f.type in LIST_TYPES and f.content_list == list_id]
        if not questions:
            index = next(i for i, f in enumerate(linked) if f.type == "from_list" and f.content_list == list_id)
            first = linked[index]
            linked[index] = first.model_copy(
                update={
                    "type": "multi_select" if list_id == LEGAL_FRAMEWORKS else "dropdown",
                    "required": True,
                    "question": None,
                }
            )
            questions = [first.tag]
        for i, f in enumerate(linked):
            if f.type == "from_list" and f.content_list == list_id:
                linked[i] = f.model_copy(
                    update={"question": questions[0] if len(questions) == 1 else "", "content_list": None}
                )
    return linked


def merge_fields(boxes: list[Box], fields: list[TemplateField]) -> list[TemplateField]:
    """After a new file: the fields kept for the boxes it still has, in their order.
    A box new in this file has no field until the admin links one."""
    keys = {b.key for b in boxes}
    return [f for f in fields if f.tag in keys]


class ProblemItem(NamedTuple):
    """One thing that stops the fields being saved: the box it is about (None for the
    template as a whole), the kind of setting that fixes it (the web focuses that control),
    which paragraph of a written text box (1-based, ``rule`` only; else None), and the
    sentence for the admin."""

    tag: str | None
    setting: ProblemSetting
    index: int | None
    message: str


def field_problem_items(boxes: list[Box], fields: list[TemplateField]) -> list[ProblemItem]:
    """What stops the fields being saved, each with where to fix it. Whether their content
    lists and parts exist is the jurisdiction's (list_problem_items)."""
    fields = modernise(fields)
    problems: list[ProblemItem] = []
    by_tag: dict[str, TemplateField] = {}
    for f in fields:
        if f.tag in by_tag:
            problems.append(
                ProblemItem(f.tag, "field", None, f"“{f.label}” is linked to the box {f.tag} more than once.")
            )
        by_tag[f.tag] = f
    keys = {b.key for b in boxes}
    for box in boxes:
        if box.key not in by_tag:
            problems.append(
                ProblemItem(box.key, "field", None, f"The box “{box.label}” ({box.key}) has no field linked to it.")
            )
    for f in fields:
        if f.tag not in keys:
            problems.append(
                ProblemItem(
                    f.tag, "field", None, f"“{f.label}” ({f.tag}) is not a box in the template: fields cannot be added."
                )
            )
        if f.type in LIST_TYPES and not f.content_list and not f.options:
            problems.append(
                ProblemItem(
                    f.tag, "options", None, f"“{f.label}” needs at least one option, or a content list to choose from."
                )
            )
        if f.type in LIST_TYPES and len(set(f.options)) != len(f.options):
            problems.append(ProblemItem(f.tag, "options", None, f"“{f.label}” has the same option twice."))
        if f.type in LIST_TYPES and not f.content_list:
            problems.extend(
                ProblemItem(
                    f.tag,
                    "options",
                    number - 1,
                    f"Option {number} of “{f.label}” is {len(o)} characters: an option can be up to {MAX_OPTION_LENGTH}.",
                )
                for number, o in enumerate(f.options, start=1)
                if len(o) > MAX_OPTION_LENGTH
            )
        if f.type == "from_list":
            question = by_tag.get(f.question or "")
            if question is None or question.type not in LIST_TYPES or not question.content_list:
                problems.append(
                    ProblemItem(
                        f.tag,
                        "question",
                        None,
                        f"Choose the question whose answers “{f.label}” prints: one that chooses from a list.",
                    )
                )
        if f.type == "written":
            problems.extend(_rule_problems(f, fields))
        if f.type == "same_as":
            problems.extend(_same_as_problems(f, by_tag))
    dictated = [f.label for f in fields if f.type == "dictated"]
    if not dictated:
        problems.append(ProblemItem(None, "dictated", None, "Link at least one box to the dictated text."))
    names = [d.strip().casefold() for d in dictated]
    repeated = list(dict.fromkeys(d for d, n in zip(dictated, names, strict=True) if names.count(n) > 1))
    if repeated:
        problems.append(
            ProblemItem(
                None,
                "dictated",
                None,
                "Each box for the dictated text is a section judges choose by its name, so each needs"
                " its own: " + ", ".join(f"“{d}”" for d in repeated) + ".",
            )
        )
    return problems


def field_problems(boxes: list[Box], fields: list[TemplateField]) -> list[str]:
    """What stops the fields being saved, in plain words; empty when they can be."""
    return [item.message for item in field_problem_items(boxes, fields)]


def list_problem_items(
    fields: list[TemplateField], lists: list[ContentList], *, judges_choose: bool
) -> list[ProblemItem]:
    """What stops the fields being saved in their jurisdiction: each content list chosen
    from, and each part printed, must be one of its own; and a template judges can choose
    (not a draft) cannot ask a required question whose list has nothing to offer
    (DIAAT-415): no judge could answer it, so no document could be made."""
    fields = modernise(fields)
    known = by_id(lists)
    by_tag = {f.tag: f for f in fields}
    problems: list[ProblemItem] = []
    for f in fields:
        lst = known.get(f.content_list or "") if f.type in LIST_TYPES else None
        if f.type in LIST_TYPES and f.content_list:
            if lst is None:
                problems.append(
                    ProblemItem(
                        f.tag,
                        "list",
                        None,
                        f"“{f.label}” chooses from a list this jurisdiction does not have: choose one of its lists.",
                    )
                )
                continue
            if judges_choose and f.required and not lst.offered:
                problems.append(
                    ProblemItem(
                        f.tag,
                        "list",
                        None,
                        f"“{f.label}” must be answered, but the list “{lst.name}” has nothing to choose from yet."
                        " Ask the Legal Text Manager to add to it in Document Content, or make the question optional.",
                    )
                )
        if f.type == "from_list":
            question = by_tag.get(f.question or "")
            lst = known.get(question.content_list or "") if question else None
        # A From a list box's part is set with its question; a question's own print settings are its list's.
        setting: ProblemSetting = "question" if f.type == "from_list" else "list"
        if lst is not None:
            for what, part in (("prints", f.part), ("heads each item with", f.heading)):
                if part and part != TITLE and lst.part(part) is None:
                    problems.append(
                        ProblemItem(
                            f.tag,
                            setting,
                            None,
                            f"“{f.label}” {what} a part the list “{lst.name}” no longer has: choose another.",
                        )
                    )
            if f.heading and lst.kind_of(f.heading) not in (None, "short_text"):
                problems.append(
                    ProblemItem(
                        f.tag,
                        setting,
                        None,
                        f"“{f.label}” heads each item with a part that is not short text: choose its title or a short text.",
                    )
                )
    for f in fields:
        for number, rule in enumerate(f.rules or [], start=1):
            question = by_tag.get(rule.field)
            lst = known.get(question.content_list or "") if question and question.type in LIST_TYPES else None
            if lst is not None and rule.answer and lst.item(rule.answer) is None:
                problems.append(
                    ProblemItem(
                        f.tag,
                        "rule",
                        number,
                        f"Paragraph {number} of “{f.label}” depends on an item the list “{lst.name}” no longer has:"
                        " choose another.",
                    )
                )
    return problems


def list_problems(fields: list[TemplateField], lists: list[ContentList], *, judges_choose: bool) -> list[str]:
    """list_problem_items, in plain words."""
    return [item.message for item in list_problem_items(fields, lists, judges_choose=judges_choose)]


def normalise_fields(fields: list[TemplateField]) -> list[TemplateField]:
    """Drop settings that do not apply to a field's type (options of a text field...)."""
    normalised = []
    modern = modernise(fields)
    by_tag = {f.tag: f for f in modern}
    for f in modern:
        choice = f.type in LIST_TYPES
        printing = f.type == "from_list" or (choice and bool(f.content_list))
        normalised.append(
            f.model_copy(
                update={
                    "options": f.options if choice and not f.content_list else [],
                    "source": None,
                    "required": f.required if f.type not in NOT_ASKED else False,
                    "empty_text": ((f.empty_text or "").strip() or None) if printing or choice else None,
                    "prefill": f.prefill if f.type == "text" else None,
                    "rules": f.rules if f.type == "written" else None,
                    "hide_label": f.hide_label and f.type not in NOT_ASKED,
                    "other": f.other and choice,
                    "content_list": f.content_list if choice else None,
                    "question": f.question if f.type == "from_list" else None,
                    "every_question": f.every_question and f.type == "from_list",
                    "part": f.part if printing and f.part != TITLE else None,
                    "print_as": f.print_as if choice or f.type == "from_list" else None,
                    "heading": f.heading if printing else None,
                    "text_before": ((f.text_before or "").strip() or None) if choice or printing else None,
                    "same_as": f.same_as if f.type == "same_as" else None,
                    # A question, or a Same as box repeating one (its copy on the judge's
                    # form is in this group); no other box is on the form.
                    "group": f.group if f.type not in NOT_ASKED or asked_copy(f, by_tag) is not None else None,
                }
            )
        )
    return normalised


def asked_copy(f: TemplateField, by_tag: dict[str, TemplateField]) -> TemplateField | None:
    """A Same as another box box that repeats a question the judge answers, as the judge's
    form asks it: that question under the box's own tag and title, never required, its
    ``same_as`` the question's tag. The form starts it with the answer given there, which
    the judge can change; left empty, it prints what that question's box prints. None for
    a box that repeats one BenchNotes fills: that stays off the form."""
    if f.type != "same_as" or not f.same_as or f.same_as == f.tag:
        return None
    source = by_tag.get(f.same_as)
    if source is None or source.type in NOT_ASKED:
        return None
    return source.model_copy(
        update={
            "tag": f.tag,
            "label": f.label,
            "required": False,
            "prefill": None,
            "hide_label": False,
            "same_as": source.tag,
            "group": f.group,
        }
    )


def asked_fields(fields: list[TemplateField]) -> list[TemplateField]:
    """The fields on the judge's form, in the admin's order: the questions, and each
    Same as another box box that repeats one (asked_copy)."""
    fields = modernise(fields)
    by_tag = {f.tag: f for f in fields}
    asked = []
    for f in fields:
        if f.type not in NOT_ASKED:
            asked.append(f)
        elif (repeated := asked_copy(f, by_tag)) is not None:
            asked.append(repeated)
    return asked


def _same_as_problems(f: TemplateField, by_tag: dict[str, TemplateField]) -> list[ProblemItem]:
    """What stops a Same as another box box being saved: it must repeat another box of the
    template, one that prints something of its own (not another Same as box)."""
    if not f.same_as:
        return [ProblemItem(f.tag, "same_as", None, f"Choose the box whose content “{f.label}” prints.")]
    source = by_tag.get(f.same_as)
    if f.same_as == f.tag:
        return [
            ProblemItem(f.tag, "same_as", None, f"“{f.label}” cannot print the same as itself: choose another box.")
        ]
    if source is None:
        msg = f"“{f.label}” prints the same as {f.same_as}, which is not a box of this template: choose another."
        return [ProblemItem(f.tag, "same_as", None, msg)]
    if source.type == "same_as":
        copied = f"“{f.label}” prints the same as “{source.label}”, which is itself a copy"
        msg = f"{copied}: choose the box “{source.label}” prints the same as."
        return [ProblemItem(f.tag, "same_as", None, msg)]
    return []


def _rule_problems(f: TemplateField, fields: list[TemplateField]) -> list[ProblemItem]:
    """What stops a written text box's paragraphs being saved."""
    if not f.rules:
        return [ProblemItem(f.tag, "rule", None, f"Write the text BenchNotes prints in “{f.label}”.")]
    by_tag = {o.tag: o for o in fields}
    asked = {o.tag for o in fields if o.type not in NOT_ASKED}
    problems: list[ProblemItem] = []
    for number, rule in enumerate(f.rules, start=1):
        which = f"paragraph {number} of “{f.label}”"
        rule_name = f"Paragraph {number} of “{f.label}”"

        def problem(message: str, number: int = number) -> None:
            problems.append(ProblemItem(f.tag, "rule", number, message))

        question = by_tag.get(rule.field)
        if not rule.field:
            pass  # printed always
        elif question is None or question.type not in ANSWER_TYPES:
            problem(f"{rule_name} depends on a question that is not a choose or yes/no question.")
        elif not rule.answer:
            problem(f"Choose the answer of “{question.label}” {which} depends on.")
        elif not question.content_list and rule.answer not in (
            YES_NO_ANSWERS if question.type == "yes_no" else question.options
        ):
            problem(f"{rule_name} depends on an answer “{question.label}” no longer has: choose another.")
        if not rule.text:
            problem(f"{rule_name} has no text to print.")
        for unknown in dict.fromkeys(
            n for n in PLACEHOLDER.findall(rule.text) if n not in asked and built_in_value_name(n) is None
        ):
            problem(f"{rule_name} prints the answer to “{unknown}”, which is not a question the judge answers.")
    return problems


def _has_answer(question: TemplateField, value: Value, answer: str) -> bool:
    if question.type == "yes_no":
        return isinstance(value, bool) and value == (answer == "yes")
    if question.type == "multi_select":
        return isinstance(value, list) and answer in value
    return value == answer


# The judge's values ----------------------------------------------------------------

MAX_TEXT_LENGTH = 5000
MAX_LONG_TEXT_LENGTH = 50_000
# What the judge types for "Other" (DIAAT-526).
MAX_OTHER_LENGTH = 200
Value = str | bool | list[str] | None


def _empty(value: Value) -> bool:
    return value is None or value == [] or (isinstance(value, str) and not value.strip())


class ValueProblem(NamedTuple):
    """One thing wrong with the values sent: ``tag`` is the box it is about (for ``unknown``, the tag sent, which is
    none of the template's); ``kind`` is ``unknown`` (a tag that is not a field the judge is asked for), ``required``
    (a required answer is missing) or ``invalid`` (an answer that does not fit its field); ``message`` is the sentence
    ``check_values`` has always given."""

    tag: str
    kind: Literal["unknown", "required", "invalid"]
    message: str


def check_values_detailed(
    fields: list[TemplateField], values: dict[str, Value], lists: dict[str, ContentList]
) -> tuple[dict[str, Value], list[TemplateField], list[ValueProblem]]:
    """The judge's values, checked against the fields, with what is wrong told apart:
    (the values kept, the required fields left empty, every problem in ``check_values``' order).

    ``problems`` holds all of them, the missing required answers too, as ``check_values`` lists them (the tags that are no
    field first, then each asked field in the admin's order); the second item is those of kind ``required``, as
    fields. The decision preview (documents/decision_preview.py) turns the second and the ``invalid`` ones into gaps
    and refuses ``unknown`` ones. Only fields the judge is asked for (asked_fields); ``lists`` are the
    jurisdiction's, by id."""
    asked = {f.tag: f for f in asked_fields(fields)}
    problems = [
        ValueProblem(tag, "unknown", f"“{tag}” is not a field of this template.") for tag in values if tag not in asked
    ]
    missing: list[TemplateField] = []
    kept: dict[str, Value] = {}
    for tag, f in asked.items():
        value = values.get(tag)
        if _empty(value):
            if f.required:
                missing.append(f)
                problems.append(ValueProblem(tag, "required", f"“{f.label}” is required."))
            continue
        problem = _value_problem(f, value, lists)
        if problem:
            problems.append(ValueProblem(tag, "invalid", problem))
        else:
            kept[tag] = _kept(value)
    return kept, missing, problems


def check_values(
    fields: list[TemplateField], values: dict[str, Value], lists: dict[str, ContentList]
) -> tuple[dict[str, Value], list[str]]:
    """The judge's values, checked against the fields: (the values kept, problems).
    Only fields the judge is asked for (asked_fields); ``lists`` are the jurisdiction's,
    by id."""
    kept, _missing, problems = check_values_detailed(fields, values, lists)
    return kept, [problem.message for problem in problems]


def source_text(field: TemplateField, fields: list[TemplateField], lists: dict[str, ContentList]) -> str:
    """Where a box BenchNotes fills gets its text, in a few words, for the decision's margin (the prototype's
    ``srcText``): "Written here", "Written here, depends on “<question>”", "From “<list>”, as chosen in
    “<question>”", "Same as “<box>”". Empty for any other kind of box. ``fields`` are the template's (modernised
    here); ``lists`` the jurisdiction's, by id."""
    by_tag = {f.tag: f for f in modernise(fields)}
    field = by_tag.get(field.tag, field)
    if field.type == "written":
        dependent = next((rule for rule in field.rules or [] if rule.field), None)
        if dependent is None:
            return "Written here"
        question = by_tag.get(dependent.field)
        return f"Written here, depends on “{question.label if question else dependent.field}”"
    if field.type == "from_list":
        question = by_tag.get(field.question or "")
        if question is None:
            return "From a list, not linked yet"
        shown = lists.get(question.content_list or "")
        return f"From “{shown.name if shown else 'a list'}”, as chosen in “{question.label}”"
    if field.type == "same_as":
        source = by_tag.get(field.same_as or "")
        return f"Same as “{source.label}”" if source else "Same as another box, not chosen yet"
    return ""


def _kept(value: Value) -> Value:
    """A value as saved: text trimmed, the judge's own answer in a choice too."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return [v.strip() for v in value]
    return value


def _choices(f: TemplateField, lists: dict[str, ContentList]) -> list[str]:
    """What the judge may answer: the options typed, or the ids of the list's items
    (those retired too: a draft may have chosen one before)."""
    if not f.content_list:
        return f.options
    lst = lists.get(f.content_list)
    return [i.id for i in lst.items] if lst else []


def _other_problem(f: TemplateField, typed: list[str]) -> str | None:
    """What is wrong with the judge's own answers to a choice (DIAAT-526): those not one
    of its options. Only a choice offering "Other" takes one, and only one."""
    label = f"“{f.label}”"
    if not typed:
        return None
    if not f.other:
        return f"{label} has a choice that is not one of its options."
    if len(typed) > 1:
        return f"{label} can have only one answer of your own."
    text = typed[0].strip()
    if not text:
        return f"Enter your own answer for {label}, or choose one of its options."
    return f"{label}: your own answer is too long." if len(text) > MAX_OTHER_LENGTH else None


def _value_problem(f: TemplateField, value: Value, lists: dict[str, ContentList]) -> str | None:
    label = f"“{f.label}”"
    if f.type == "multi_select":
        if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
            return f"{label} has a choice that is not one of its options."
        allowed = _choices(f, lists)
        return _other_problem(f, [v for v in value if v not in allowed])
    if f.type == "yes_no":
        return None if isinstance(value, bool) else f"{label} must be yes or no."
    if not isinstance(value, str):
        return f"{label} must be text."
    text = value.strip()
    if f.type == "dropdown":
        return None if text in _choices(f, lists) else _other_problem(f, [text])
    if f.type == "date":
        try:
            date.fromisoformat(text)
        except ValueError:
            return f"{label} must be a date."
        return None
    if f.type == "number":
        try:
            number = Decimal(text)
        except InvalidOperation:
            return f"{label} must be a number."
        return None if number.is_finite() else f"{label} must be a number."
    limit = MAX_LONG_TEXT_LENGTH if f.type == "long_text" else MAX_TEXT_LENGTH
    return f"{label} is too long." if len(text) > limit else None


@dataclass
class FillContext:
    """What BenchNotes itself fills in."""

    jurisdiction_name: str
    year: int
    # Dictated box tag -> its text (DIAAT-416: each section's own).
    dictated_texts: dict[str, str]
    # The jurisdiction's content lists, by id.
    lists: dict[str, ContentList] = field(default_factory=dict)
    # The signed-in judge's name, and the day the document is made: for written text.
    judge_name: str = ""
    today: date | None = None


# What goes in a box: plain text, or formatted paragraphs.
BoxContent = str | list[BoxParagraph]


def box_text(fields: list[TemplateField], values: dict[str, Value], context: FillContext) -> dict[str, BoxContent]:
    """What goes in each box; a box with nothing (an optional field left empty, or no
    item chosen and no "when there is nothing to print" text) is absent."""
    fields = modernise(fields)
    by_tag = {f.tag: f for f in fields}
    texts: dict[str, BoxContent] = {}
    # Copies the judge answered: they print their own answer, even one with nothing to
    # print, never their question's.
    answered: set[str] = set()
    for f in fields:
        content: BoxContent | None
        if f.type == "written":
            content = _plain_if_one_line(_written_paragraphs(f, fields, values, context))
        elif f.type == "dictated":
            content = context.dictated_texts.get(f.tag)
        elif f.type == "from_list":
            question = by_tag.get(f.question or "")
            content = _list_print(f, question, _chosen_for(f, question, fields, values), context)
        elif f.type == "same_as":
            asked = asked_copy(f, by_tag)
            if asked is None or _empty(values.get(f.tag)):
                continue  # below, once the box it repeats has its content
            # The judge's own answer to the copy of a question on their form.
            answered.add(f.tag)
            content = _answer_print(asked, values.get(f.tag), context)
        else:
            content = _answer_print(f, values.get(f.tag), context)
        if content and (not isinstance(content, str) or content.strip()):
            texts[f.tag] = content
    for f in fields:
        if f.type == "same_as" and f.tag not in answered and f.same_as in texts:
            texts[f.tag] = copy.deepcopy(texts[f.same_as])
    return texts


def _answer_print(f: TemplateField, value: Value, context: FillContext) -> BoxContent | None:
    """What a question's box prints of its answer."""
    if f.type in LIST_TYPES:
        return _list_print(f, f, value, context)
    if f.type == "long_text":
        return _long_text_paragraphs(value)
    return _printed_answer(f, value, context)


def _printed_answer(f: TemplateField, value: Value, context: FillContext) -> str | None:
    """A question's answer as plain text, as its box prints it (a list question: as one
    line); None when it was not answered."""
    if _empty(value):
        return None
    if f.type == "date":
        return _long_date(date.fromisoformat(str(value)))
    if f.type == "yes_no":
        return "Yes" if value else "No"
    if f.type in LIST_TYPES:
        printed = _list_print(f, f, value, context)
        if isinstance(printed, list):
            return ", ".join(p.shown_text for p in printed)
        return printed
    if f.type == "long_text":
        return " ".join(str(value).split())
    return str(value)


def _long_date(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def _long_text_paragraphs(value: Value) -> list[BoxParagraph] | None:
    """A long text answer as the judge typed it: a paragraph for each line."""
    if not isinstance(value, str):
        return None
    return [BoxParagraph(text=line.strip()) for line in value.splitlines() if line.strip()] or None


def _chosen_for(
    box: TemplateField, question: TemplateField | None, fields: list[TemplateField], values: dict[str, Value]
) -> Value:
    """What a From a list box prints the items of: those chosen in its question, or with
    ``every_question`` in each question on that question's list."""
    if question is None:
        return None
    if not (box.every_question and question.content_list):
        return values.get(question.tag)
    # A copy of a question on the list (asked_copy) chooses from it too.
    return [
        item
        for q in asked_fields(fields)
        if q.type in LIST_TYPES and q.content_list == question.content_list
        for item in _chosen(q, values.get(q.tag))
    ]


def _chosen(question: TemplateField, value: Value) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    return [value] if isinstance(value, str) and value.strip() else []


def _list_print(
    box: TemplateField, question: TemplateField | None, value: Value, context: FillContext
) -> BoxContent | None:
    """What a box prints of the items (or typed options) chosen in ``question``, in the
    list's order whatever order they were chosen in: ``box``'s part of them, as its
    print settings say. Nothing to print: its "when there is nothing to print" text,
    else None (the box and its line go)."""
    printed = _list_content(box, question, value, context) if question is not None else None
    if not printed:
        return box.empty_text or None
    before = box.text_before
    if not before:
        return printed
    if isinstance(printed, str):
        return f"{before} {printed}"
    return [BoxParagraph(text=before), *printed]


def _own_answers(box: TemplateField, question: TemplateField, chosen: list[str], known: set[str]) -> list[str]:
    """The judge's own answers among those chosen (DIAAT-526): not one of ``known`` (the
    options, or the list's item ids), from a question offering "Other". A box printing
    every question on the list prints theirs too: check_values took them only from those
    questions that offer it."""
    if not (question.other or box.every_question):
        return []
    return list(dict.fromkeys(c.strip() for c in chosen if c not in known and c.strip()))


def _list_content(box: TemplateField, question: TemplateField, value: Value, context: FillContext) -> BoxContent | None:
    answers = _chosen(question, value)
    chosen = set(answers)
    if not chosen:
        return None
    lst = context.lists.get(question.content_list) if question.content_list else None
    if question.content_list and lst is None:
        return None
    if lst is None:
        # Typed options: in the admin's order; the judge's own answer after them.
        own = _own_answers(box, question, answers, set(question.options))
        return _strings_print([o for o in question.options if o in chosen] + own, box.print_as)
    items = [i for i in lst.items if i.id in chosen]
    # The judge's own answer stands for every part of its item: after the list's items.
    own = _own_answers(box, question, answers, {i.id for i in lst.items})
    part = box.part or TITLE
    kind = lst.kind_of(part)
    if kind == "long_text":
        paragraphs: list[BoxParagraph] = []
        for item in items:
            text = item.value(part)
            if not isinstance(text, str) or not text.strip():
                continue
            heading = item.value(box.heading) if box.heading and lst.kind_of(box.heading) == "short_text" else ""
            if isinstance(heading, str) and heading.strip():
                paragraphs.append(BoxParagraph(text=heading.strip(), bold=True))
            paragraphs.extend(box_paragraphs(markdown_to_blocks(text)))
        paragraphs.extend(BoxParagraph(text=o) for o in own)
        return paragraphs or None
    if kind == "lines":
        strings = [line for item in items for line in item.value(part) if isinstance(line, str) and line.strip()]
    elif kind == "short_text":
        strings = [v.strip() for item in items if isinstance(v := item.value(part), str) and v.strip()]
    else:
        return None
    return _strings_print(strings + own, box.print_as)


def _strings_print(strings: list[str], print_as: PrintAs | None) -> BoxContent | None:
    if not strings:
        return None
    if print_as == "lines":
        return [BoxParagraph(text=s) for s in strings]
    if print_as == "letters":
        return [
            BoxParagraph(text=s, label=_list_label(1, number), left_indent_pt=_LIST_INDENT_PT)
            for number, s in enumerate(strings, start=1)
        ]
    return ", ".join(strings)


def _plain_if_one_line(paragraphs: list[BoxParagraph]) -> BoxContent | None:
    """One paragraph of plain text prints as the box's own text, as a "Filled by
    BenchNotes" box printed the jurisdiction's name or the year before written text."""
    if not paragraphs:
        return None
    if len(paragraphs) == 1:
        (only,) = paragraphs
        plain = not (only.label or only.bold or only.italic or only.underline or only.left_indent_pt)
        if plain and all(not (r.bold or r.italic) for r in only.runs):
            return only.text
    return paragraphs


# DIAAT-412: an answer in a rule's text, by its question's tag. Double braces, which
# legal text does not use, so text saved before them is never read as one.
PLACEHOLDER = re.compile(r"\{\{([^{}\n]+)\}\}")
# Where an empty answer was, while what surrounds it is tidied away: _GONE as it was,
# _GONE_WITH_COMMA once a comma next to it has gone too (one comma per answer).
_GONE = "\x00"
_GONE_WITH_COMMA = "\x01"
_ANY_GONE = f"[{_GONE}{_GONE_WITH_COMMA}]"
# Underlining around nothing but empty answers: markdown_to_blocks would underline the
# whole paragraph for it, so it goes before the text is read.
_EMPTY_UNDERLINE = re.compile(r"<u>(?:[\s*_`,]*\{\{([^{}\n]+)\}\})+[\s*_`,]*</u>", re.IGNORECASE)
# An answer given, held as one character while the text around empty ones is tidied.
_GIVEN = "\x02"
# What goes around an empty answer, tidied until none is left: answers side by side as
# one, which can still take a comma if either could; one comma next to it (after it,
# else before it); brackets around nothing else.
_TIDY_EMPTY = (
    (re.compile(rf"(?P<keep>{_ANY_GONE})\s*{_ANY_GONE}"), lambda m: _GONE if _GONE in m[0] else _GONE_WITH_COMMA),
    (re.compile(rf"(?P<keep>{_GONE})\s*,[ \t]*"), _GONE_WITH_COMMA),
    (re.compile(rf"[ \t]*,\s*(?P<keep>{_GONE})"), _GONE_WITH_COMMA),
    (re.compile(rf"\(\s*(?P<keep>{_ANY_GONE})\s*\)"), None),
    (re.compile(rf"\[\s*(?P<keep>{_ANY_GONE})\s*\]"), None),
)
_SPACED_GONE = re.compile(rf"([ \t]*){_ANY_GONE}([ \t]*)")

# A paragraph's text as characters, each with the run (bold, italic) it is in.
_Styled = list[tuple[str, bool, bool]]


def _without_empty_underlining(text: str, answers: dict[str, str]) -> str:
    def empty(match: re.Match[str]) -> bool:
        return all(answers.get(tag) == "" for tag in PLACEHOLDER.findall(match[0]))

    return _EMPTY_UNDERLINE.sub(lambda m: re.sub(r"</?u>", "", m[0], flags=re.IGNORECASE) if empty(m) else m[0], text)


def _replaced(chars: _Styled, match: re.Match[str], keep: str | Callable[[re.Match[str]], str] | None) -> _Styled:
    """``chars`` with the match's text replaced by its ``keep`` group (or by ``keep``, or
    what it gives for the match), in the style of the first character it replaces."""
    kept = keep(match) if callable(keep) else keep or match["keep"]
    _, bold, italic = chars[match.start()]
    return [*chars[: match.start()], *((c, bold, italic) for c in kept), *chars[match.end() :]]


def _tidied(chars: _Styled) -> _Styled:
    """The paragraph with each empty answer gone, and with it what would show it was there:
    brackets around nothing else, a comma, and spaces. One space is left between words;
    none at either end, before punctuation or a closing bracket, or after an opening one."""
    while True:
        text = "".join(c for c, _, _ in chars)
        for pattern, keep in _TIDY_EMPTY:
            match = pattern.search(text)
            if match:
                chars = _replaced(chars, match, keep)
                break
        else:
            break
    while True:
        text = "".join(c for c, _, _ in chars)
        match = _SPACED_GONE.search(text)
        if not match:
            return chars
        before, after = text[: match.start()], text[match.end() :]
        between_words = bool(before.strip() and after.strip() and after[0] not in ".,;:!?)]" and before[-1] not in "([")
        space: _Styled = []
        if between_words and (match[1] or match[2]):
            # One space, in the style of the first that was there.
            _, bold, italic = chars[match.start()] if match[1] else chars[match.end() - 1]
            space = [(" ", bold, italic)]
        chars = [*chars[: match.start()], *space, *chars[match.end() :]]


def _answered(block: ContentBlock, answers: dict[str, str]) -> ContentBlock | None:
    """The block with each placeholder of ``answers`` replaced by the answer as typed, on
    one line: filled in after the admin's Markdown is read, so nothing in an answer can
    format the document. An empty answer goes with what would show it was there (see
    _tidied); None when nothing is left of the block."""
    if not isinstance(block, Paragraph | Heading) or not any(PLACEHOLDER.search(r.text) for r in [block, *block.runs]):
        return block
    runs = block.runs or [TextRun(text=block.text, bold=block.bold, italic=getattr(block, "italic", False))]
    given: list[str] = []

    def mark(m: re.Match[str]) -> str:
        if m[1] not in answers:
            return m[0]
        answer = " ".join(answers[m[1]].split())
        if not answer:
            return _GONE
        given.append(answer)
        return _GIVEN

    # The admin's text alone is tidied, each answer given held as one character, so the
    # work does not grow with the answers.
    chars: _Styled = [(c, r.bold, r.italic) for r in runs for c in PLACEHOLDER.sub(mark, r.text)]
    if any(c in (_GONE, _GONE_WITH_COMMA) for c, _, _ in chars):
        chars = _tidied(chars)
        if not "".join(c for c, _, _ in chars).strip():
            return None
    answers_given = iter(given)
    filled = [
        TextRun(
            text="".join(next(answers_given) if c == _GIVEN else c for c, _, _ in group),
            bold=bold,
            italic=italic,
        )
        for (bold, italic), group in groupby(chars, key=lambda styled: (styled[1], styled[2]))
    ]
    text = "".join(r.text for r in filled)
    return block.model_copy(update={"text": text, "runs": filled if block.runs else []})


def answer_paragraphs(text: str, answers: dict[str, str]) -> list[BoxParagraph]:
    """A rule's text (Markdown) as paragraphs, with ``{{Tag}}`` replaced by the answers to
    those questions. An empty answer leaves no gap; placeholders naming no question stay.
    A list item left with nothing goes, its next paragraph, if any, taking its place."""
    blocks: list[ContentBlock] = []
    promote = False
    for block in markdown_to_blocks(_without_empty_underlining(text, answers)):
        answered = _answered(block, answers)
        if answered is None:
            # An empty item's bullet waits for its first paragraph with something left.
            if isinstance(block, Paragraph) and block.list_level is not None and not block.list_continued:
                promote = True
            elif not (isinstance(block, Paragraph) and block.list_continued):
                promote = False
            continue
        if promote and isinstance(answered, Paragraph) and answered.list_continued:
            answered = answered.model_copy(update={"list_continued": False})
        promote = False
        blocks.append(answered)
    return box_paragraphs(blocks)


def _written_paragraphs(
    f: TemplateField, fields: list[TemplateField], values: dict[str, Value], context: FillContext
) -> list[BoxParagraph]:
    """A written text box's paragraphs that print (those always printed, and those whose
    answer the judge gave), in its order, with the answers and values they print filled in."""
    by_tag = {o.tag: o for o in fields}
    paragraphs: list[BoxParagraph] = []
    for rule in f.rules or []:
        if not rule.text.strip():
            continue
        if rule.field:
            question = by_tag.get(rule.field)
            if question is None or not _has_answer(question, values.get(rule.field), rule.answer):
                continue
        paragraphs.extend(answer_paragraphs(rule.text, _answers_in(rule.text, by_tag, values, context)))
    return paragraphs


def _answers_in(
    text: str, by_tag: dict[str, TemplateField], values: dict[str, Value], context: FillContext
) -> dict[str, str]:
    """What each ``{{Name}}`` in ``text`` prints: a question's answer (a question named
    as a built-in value is the question, but not {{BenchNotes.Name}}), else the built-in
    value."""
    answers: dict[str, str] = {}
    for name in PLACEHOLDER.findall(text):
        question = by_tag.get(name)
        built_in = built_in_value_name(name)
        if question is not None and question.type not in NOT_ASKED and not name.startswith(BUILT_IN_PREFIX):
            answers[name] = _printed_answer(question, values.get(name), context) or ""
        elif built_in is not None:
            answers[name] = _built_in_value(built_in, context)
    return answers


def _built_in_value(name: str, context: FillContext) -> str:
    if name == "Judge":
        return context.judge_name
    if name == "Jurisdiction":
        return context.jurisdiction_name
    if name == "Year":
        return str(context.year)
    return _long_date(context.today or datetime.now(UTC).date())


_ROMAN = (
    (1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
    (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"),
)  # fmt: skip
_LIST_INDENT_PT = 36.0


def _alphabetic(number: int) -> str:
    """1 → a, 26 → z, 27 → aa: never back to a."""
    letters = ""
    while number > 0:
        number, rest = divmod(number - 1, 26)
        letters = chr(ord("a") + rest) + letters
    return letters


def _roman(number: int) -> str:
    numeral = ""
    for value, letters in _ROMAN:
        count, number = divmod(number, value)
        numeral += letters * count
    return numeral


def _list_label(level: int, number: int) -> str:
    if level == 1:
        return f"({_alphabetic(number)})"
    if level == 2:
        return f"({_roman(number)})"
    return "•"


def box_paragraphs(blocks: list[ContentBlock]) -> list[BoxParagraph]:
    """Document blocks (from the Legal Text Manager's Markdown) as a box's paragraphs.
    Lists are written out, (a) then (i), or a bullet, as the template's own numbering
    would not match them; each list nested in another is indented further."""
    paragraphs: list[BoxParagraph] = []
    counters: dict[int, int] = {}
    for block in blocks:
        if isinstance(block, Heading):
            counters.clear()
            runs = tuple(BoxRun(r.text, r.bold, r.italic) for r in block.runs)
            paragraphs.append(BoxParagraph(text=block.text, bold=True, underline=block.underline, runs=runs))
            continue
        if not isinstance(block, Paragraph):
            continue
        level = block.list_level
        if level is None or level < 0:
            counters.clear()
            label, indent = None, block.left_indent_pt
        elif block.list_continued:
            # More of the same item: under its text, without a label of its own.
            label, indent = None, block.left_indent_pt or _LIST_INDENT_PT * ((block.list_depth or 0) + 1)
        else:
            ordered = block.list_ordered if block.list_ordered is not None else level > 0
            depth = block.list_depth if block.list_depth is not None else level
            for deeper in [k for k in counters if k > depth]:
                del counters[deeper]
            if ordered:
                counters[depth] = counters.get(depth, 0) + 1
                label = _list_label(level, counters[depth])
            else:
                counters.pop(depth, None)
                label = "•"
            indent = block.left_indent_pt or _LIST_INDENT_PT * (depth + 1)
        # Formatted within the line: the runs carry all of its bold and italic (a
        # quote's too), rather than one bold word making the whole paragraph bold.
        runs = tuple(BoxRun(r.text, r.bold, r.italic) for r in block.runs)
        paragraphs.append(
            BoxParagraph(
                text=block.text,
                label=label,
                bold=block.bold and not runs,
                italic=block.italic and not runs,
                underline=block.underline,
                left_indent_pt=indent,
                runs=runs,
            )
        )
    return paragraphs


def fill_template(data: bytes, texts: dict[str, BoxContent], output_path: Path) -> Path:
    """Fill the template's boxes and save it. An empty box is removed, and its paragraph
    too when every box in that paragraph is empty. The saved document has no content
    controls (DIAAT-437): each box's text stays, as ordinary text the judge can edit."""
    doc = WordDocument(document=Document(io.BytesIO(data)))
    empty: list[Any] = []
    for sdt in _leaf_controls(doc):
        key = _control_key(sdt)
        text = texts.get(key or "")
        if isinstance(text, list) and text:
            doc.set_content_control_blocks(sdt, text)
        elif isinstance(text, str) and text:
            doc.set_content_control_text(sdt, text)
        else:
            empty.append(sdt)
    empty_ids = {id(sdt) for sdt in empty}
    for sdt in empty:
        paragraph = next((a for a in sdt.iterancestors() if a.tag == qn("w:p")), None)
        if paragraph is None or paragraph.getparent() is None:
            parent = sdt.getparent()
            _remove(sdt)
            if parent is not None and parent.tag == qn("w:tc") and not parent.findall(qn("w:p")):
                parent.append(parent.makeelement(qn("w:p")))
            continue
        in_paragraph = [
            s
            for s in paragraph.iter(qn("w:sdt"))
            if not s.xpath(".//*[local-name()='sdtContent']//*[local-name()='sdt']")
        ]
        container = paragraph.getparent()
        last_in_cell = container.tag == qn("w:tc") and len(container.findall(qn("w:p"))) == 1
        if all(id(s) in empty_ids for s in in_paragraph):
            if last_in_cell:
                for child in list(paragraph):
                    if child.tag != qn("w:pPr"):
                        paragraph.remove(child)
            else:
                container.remove(paragraph)
        else:
            _remove(sdt)
    doc.remove_content_controls()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output_path)
    return output_path


def _remove(sdt: Any) -> None:
    parent = sdt.getparent()
    if parent is not None:
        parent.remove(sdt)


# The dictated text -----------------------------------------------------------------


class _BlockText(HTMLParser):
    """The editor's HTML as plain paragraphs: one per paragraph, heading or list item."""

    _BLOCKS = frozenset({"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"})

    def __init__(self) -> None:
        super().__init__()
        self.paragraphs: list[str] = []
        self._parts: list[str] = []
        self._bullet = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._BLOCKS:
            self._flush()
            self._bullet = tag == "li"
        elif tag == "br":
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BLOCKS:
            self._flush()

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def _flush(self) -> None:
        text = "".join(self._parts).strip()
        self._parts = []
        if text:
            self.paragraphs.append(f"• {text}" if self._bullet else text)

    def close(self) -> None:
        super().close()
        self._flush()


def dictation_sections(fields: list[TemplateField]) -> list[TemplateField]:
    """The template's dictation sections (DIAAT-416): its dictated boxes, in its order."""
    return [f for f in fields if f.type == "dictated"]


def sections_cover(fields: list[TemplateField], sections: dict[str, list[str]], transcript: list[str]) -> bool:
    """Whether the sections hold exactly what was dictated, in the template's order:
    nothing in the stored transcript is missing from the document, nor the reverse."""
    return [text for f in dictation_sections(fields) for text in sections.get(f.tag, [])] == transcript


def unknown_sections(fields: list[TemplateField], sections: dict[str, list[str]]) -> list[str]:
    """The sections sent that are none of the template's (its fields may have changed
    since the judge began): their dictation would have no box to go in."""
    tags = {f.tag for f in dictation_sections(fields)}
    return [tag for tag in sections if tag not in tags]


def dictated_texts(
    fields: list[TemplateField], sections: dict[str, list[str]] | None, transcript: list[str], notes_html: str | None
) -> dict[str, str]:
    """Each dictated box's text (DIAAT-416): its own section's dictation only, and the
    judge's typed notes after the last section's. With no sections (one box, or a page
    from before them), all of it, notes too, goes in the first box, as before sections."""
    tags = [f.tag for f in dictation_sections(fields)]
    if not tags:
        return {}
    if sections is None:
        return {tag: dictated_text(transcript, notes_html) if tag == tags[0] else "" for tag in tags}
    texts = {tag: dictated_text(sections.get(tag, []), None) for tag in tags}
    texts[tags[-1]] = dictated_text(sections.get(tags[-1], []), notes_html)
    return texts


def dictated_text(transcript: list[str], notes_html: str | None) -> str:
    """A dictated box's text: what was dictated, then the judge's own text."""
    paragraphs = [t.strip() for t in transcript if t and t.strip()]
    if notes_html:
        parser = _BlockText()
        parser.feed(notes_html)
        parser.close()
        paragraphs.extend(parser.paragraphs)
    return "\n\n".join(paragraphs)

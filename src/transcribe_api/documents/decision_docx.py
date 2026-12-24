"""The decision as a Word file, made from the decision document's own block contents (DIAAT-547, DIAAT-544, DIAAT-562,
D10, D40; spec ``decision-ask.md`` unit ``decision-4-api-docx-from-blocks``).

Today's renderer (the submission route) makes the file from the answers: ``box_text`` then ``fill_template``. The
decision's file is made from what the page shows: ``texts_of(document)`` takes each block's paragraphs, the judge's
edits and the gap markers included, and gives them to the **same** ``fill_template`` (no second filler). So an edit
reaches the file (DIAAT-544 AC 6.1.2), the page and the file hold the same words, and for a complete, unedited draft the
file is the one the submission route writes (the parity tests prove it).

What is in the file, and what is not:

* every box that prints: its paragraphs (a plain string for one unformatted paragraph, else formatted paragraphs);
* a box that is ``empty_optional`` (or prints nothing) is absent, so ``fill_template`` removes it, and its paragraph when
  every box in it is empty, as it does today;
* a gap prints its marker (DA-9: ``[<label>]``, ``[<label>: nothing dictated yet]``), never silently left out (D10);
* while the document is incomplete, a first paragraph says ``DRAFT – incomplete`` (bold, centred; ``document.notice``);
* nothing screen-only: no margin labels, no "Edited" chips, no quote times (DA-15, DA-17).

TODO(product owner): the notice line, the markers and the file name's ``(draft)`` suffix are D10 / DA-9 defaults and
a judicial-output decision (spec section 5, item 4); ``DRAFT_NOTICE`` (``decision_model``), ``decision_preview.marker_of``
and ``DRAFT_SUFFIX`` here are the one place each is set.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.text.paragraph import Paragraph as DocxParagraph

from transcribe_api.documents.decision_model import Block, DecisionDocument, Paragraph
from transcribe_api.documents.uploaded_templates import BoxContent, TemplateField, fill_template

DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# The file name (DA-9): "<case reference> decision.docx", "<case reference> decision (draft).docx" while incomplete.
FILE_STEM = "decision"
DRAFT_SUFFIX = "(draft)"
EXTENSION = ".docx"
MAX_FILE_NAME_LENGTH = 100
# What a file name cannot hold on the systems judges use, and control characters: each becomes a hyphen (DIAAT-544).
_UNSAFE_FILE_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]')


def _plain(paragraph: Paragraph) -> bool:
    """A paragraph with nothing but text: no label, indent or formatting (also none inside its runs)."""
    return not (
        paragraph.label
        or paragraph.bold
        or paragraph.italic
        or paragraph.underline
        or paragraph.left_indent_pt
        or any(run.bold or run.italic for run in paragraph.runs or [])
    )


def _prints_as_text(block: Block, blocks: dict[str, Block]) -> bool:
    """Whether today's renderer gives this box its words as one string (``\\n\\n`` between paragraphs) and not as a
    list of paragraphs: a dictated box does (``dictated_texts``), so does a Same as box that repeats one. The page's
    ``Paragraph`` cannot tell the two (a dictated box and a long answer typed on several lines are both plain
    paragraphs), and the two are written differently into Word (a string in a box inside a line is one paragraph with a
    blank line between; a list there is one line each, and a string with a single line break is left-aligned), so the
    kind of block decides."""
    if block.kind == "dictated":
        return True
    if block.kind != "same_as" or block.depends_on is None:
        return False
    sources = [b for b in blocks.values() if b.label == block.depends_on and b is not block]
    return bool(sources) and all(b.kind == "dictated" for b in sources)


def texts_of(document: DecisionDocument) -> dict[str, BoxContent]:
    """What goes in each box of the file: each block's ``paragraphs`` as its ``BoxContent``.

    A block that prints nothing (``empty_optional``, no paragraphs, or only paragraphs with no words) is absent:
    ``fill_template`` removes its box and, when every box in it is empty, its paragraph. A gap block prints its marker,
    which is its paragraph. The content is a plain string when it is one unformatted paragraph; a list of
    ``BoxParagraph`` when there are several or one has a label, an indent or bold or italic text; and, for the words
    of a dictated box (see ``_prints_as_text``), one string with a blank line between paragraphs, which is what the
    submission route gives ``fill_template`` for them, so that an unedited draft is the same file (BD-decision-4-2)."""
    texts: dict[str, BoxContent] = {}
    for tag, block in document.blocks.items():
        if block.state == "empty_optional":
            continue
        paragraphs = block.paragraphs
        if not any(p.text.strip() for p in paragraphs):
            continue
        if len(paragraphs) == 1 and _plain(paragraphs[0]):
            texts[tag] = paragraphs[0].text
        elif all(_plain(p) for p in paragraphs) and _prints_as_text(block, document.blocks):
            texts[tag] = "\n\n".join(p.text for p in paragraphs)
        else:
            texts[tag] = [p.to_box_paragraph() for p in paragraphs]
    return texts


def _put_notice_first(path: Path, notice: str) -> None:
    """Insert ``notice`` as the first body paragraph, bold and centred (D10). Inserted as the body's first element, even
    when the first thing is a table, and the body's last element stays its ``w:sectPr``."""
    document = Document(str(path))
    body = document.element.body
    element = OxmlElement("w:p")
    body.insert(0, element)
    paragraph = DocxParagraph(element, document._body)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.add_run(notice).bold = True
    document.save(str(path))


def render_decision_docx(content: bytes, document: DecisionDocument, output_dir: Path) -> Path:
    """The Word file of ``document``, made from the template file ``content`` (the pinned revision's), in ``output_dir``.

    ``fill_template(content, texts_of(document), path)``, then when ``document.incomplete`` the notice line first.
    Returns the path. A render that fails raises and leaves **no file** in ``output_dir`` (DIAAT-544 AC 6.1.4): the
    half-made file of judge text is deleted here."""
    path = output_dir / f"decision-{uuid.uuid4()}{EXTENSION}"
    try:
        fill_template(content, texts_of(document), path)
        if document.incomplete and document.notice:
            _put_notice_first(path, document.notice)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def case_reference_of(fields: list[TemplateField], values: dict[str, Any]) -> str | None:
    """The case reference the judge gave: the first text answer in the template's order (D41, as the submission route
    takes it for the stored dictation's ``reference_key``)."""
    for field in fields:
        value = values.get(field.tag)
        if field.type == "text" and isinstance(value, str) and value.strip():
            return value.strip()
    return None


def decision_file_name(case_reference: str | None, incomplete: bool) -> str:
    """``<case reference> decision.docx``, or ``<case reference> decision (draft).docx`` while incomplete (DA-9).

    Each of ``\\ / : * ? " < > |`` and each control character in the reference becomes a hyphen, runs of spaces become
    one, leading and trailing spaces and dots go, and the whole name is at most 100 characters (the reference is cut to
    fit). An empty reference gives ``decision.docx``."""
    tail = f"{FILE_STEM} {DRAFT_SUFFIX}{EXTENSION}" if incomplete else f"{FILE_STEM}{EXTENSION}"
    reference = " ".join(_UNSAFE_FILE_NAME_CHARS.sub("-", case_reference or "").split())
    room = MAX_FILE_NAME_LENGTH - len(tail) - 1  # the space between them
    reference = reference[: max(room, 0)].strip(" .")
    return f"{reference} {tail}" if reference else tail


def content_disposition(name: str) -> str:
    """``attachment`` with an ASCII fallback and the real name percent-encoded (RFC 6266). The fallback keeps to
    characters the web's reader (``lib/download.ts``, which takes the first ``filename`` it finds) can use: no quote,
    semicolon, percent or backslash, nothing outside printable ASCII."""
    fallback = "".join(c if " " <= c <= "~" and c not in "\"';%\\" else "_" for c in name)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"

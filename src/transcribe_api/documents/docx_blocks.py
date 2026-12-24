"""A Word document read back as blocks for an on-screen preview (DIAAT-563, D10).

The preview of a template shows the filled document next to the form. The .docx the
admin can download stays the document a judge would get; this is an approximation of
it: the text of the body in order, with headings, list items, table rows and each run's
bold, italic and underline. Headers, footers, images and shapes are left out, and so is
a block with no text.

It is read from the filled file, not worked out from the template, so what is shown is
what the fill wrote and cannot drift from the download.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml.ns import qn

# The most text a preview carries. A longer document is cut at a block, and says so.
MAX_PREVIEW_TEXT_BYTES = 200_000

_HEADING_STYLE = re.compile(r"^heading\s*([1-9])$", re.IGNORECASE)
# A list label the fill writes into the text (uploaded_templates._list_label), at the start of a paragraph.
_WRITTEN_LABEL = re.compile(r"^(•|\([a-z]{1,4}\)) ")
_LIST_INDENT_PT = 36.0  # uploaded_templates._LIST_INDENT_PT: the indent of each level of a written list
_CELL_SEPARATOR = " | "

_TEXT_BREAK_TAGS = {qn("w:br"): "\n", qn("w:cr"): "\n", qn("w:tab"): "\t", qn("w:noBreakHyphen"): "-"}


@dataclass(frozen=True)
class Run:
    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"text": self.text}
        for name in ("bold", "italic", "underline"):
            if getattr(self, name):
                out[name] = True
        return out


@dataclass
class Block:
    kind: str  # heading, paragraph, list_item, table_row
    text: str
    level: int | None = None
    runs: list[Run] = field(default_factory=list)
    # A table row: the text of each cell.
    cells: list[str] | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "text": self.text}
        if self.level is not None:
            out["level"] = self.level
        # Runs only where they say something the text does not: some formatting.
        if any(r.bold or r.italic or r.underline for r in self.runs):
            out["runs"] = [r.as_dict() for r in self.runs]
        if self.cells is not None:
            out["cells"] = self.cells
        return out


@dataclass
class Blocks:
    blocks: list[Block]
    # True when the document had more text than MAX_PREVIEW_TEXT_BYTES and was cut at a block.
    truncated: bool = False


def is_on(properties: Any, name: str) -> bool:
    """Whether a run property such as ``w:b`` is on (present, and not val false/0/none)."""
    if properties is None:
        return False
    element = properties.find(qn(name))
    if element is None:
        return False
    value = element.get(qn("w:val"))
    return value is None or value.lower() not in {"0", "false", "off", "none"}


def run_of(run: Any) -> Run | None:
    """One ``w:r`` as a Run, or None when it holds no text (or is hidden). Page breaks add
    nothing, a line break is "\\n", a tab "\\t". Shared with the layout reader
    (``template_layout``), so the two read a run alike."""
    properties = run.find(qn("w:rPr"))
    if is_on(properties, "w:vanish"):
        return None
    parts: list[str] = []
    for node in run:
        if node.tag == qn("w:t"):
            parts.append(node.text or "")
        elif node.tag in _TEXT_BREAK_TAGS:
            # A page break is not a line.
            parts.append("" if node.get(qn("w:type")) == "page" else _TEXT_BREAK_TAGS[node.tag])
    text = "".join(parts)
    if not text:
        return None
    underline = False
    if properties is not None:
        u = properties.find(qn("w:u"))
        underline = u is not None and (u.get(qn("w:val")) or "single").lower() != "none"
    return Run(text, is_on(properties, "w:b"), is_on(properties, "w:i"), underline)


def _runs_of(paragraph: Any) -> list[Run]:
    """The paragraph's runs in order, boxes and links included, with their text and
    bold, italic and underline. Deleted text, hidden text and drawn text boxes are not
    part of it; an image or shape has no text."""
    runs: list[Run] = []
    for run in paragraph.iter(qn("w:r")):
        if any(a.tag in (qn("w:del"), qn("w:txbxContent")) for a in run.iterancestors()):
            continue
        found = run_of(run)
        if found is not None:
            runs.append(found)
    return runs


def _merged(runs: list[Run]) -> list[Run]:
    """Neighbouring runs with the same formatting as one (Word splits runs freely)."""
    merged: list[Run] = []
    for run in runs:
        if merged and (merged[-1].bold, merged[-1].italic, merged[-1].underline) == (
            run.bold,
            run.italic,
            run.underline,
        ):
            merged[-1] = Run(merged[-1].text + run.text, run.bold, run.italic, run.underline)
        else:
            merged.append(run)
    return merged


def style_names(document: Any) -> dict[str, str]:
    """The document's paragraph styles: style id to style name ("Heading 1")."""
    names: dict[str, str] = {}
    for style in document.styles.element.findall(qn("w:style")):
        name = style.find(qn("w:name"))
        style_id = style.get(qn("w:styleId"))
        if style_id is not None and style_id not in names:
            names[style_id] = (name.get(qn("w:val")) if name is not None else "") or ""
    return names


def heading_level(style: str, properties: Any) -> int | None:
    """The heading level (1 to 9) of a paragraph with this style name and ``w:pPr``, or None:
    style "Heading n", "Title" (1), or an outline level (``w:outlineLvl`` 0 to 8, 9 is body text)."""
    heading = _HEADING_STYLE.match(style)
    outline = None if properties is None else properties.find(qn("w:outlineLvl"))
    if not (heading or style.lower() == "title" or (outline is not None and (outline.get(qn("w:val")) or "9") != "9")):
        return None
    if heading:
        return int(heading.group(1))
    if outline is not None and style.lower() != "title":
        return int(outline.get(qn("w:val")) or 0) + 1
    return 1


class _Reader:
    def __init__(self, document: Any) -> None:
        self._style_names = style_names(document)

    def _style_name(self, paragraph: Any) -> str:
        style_id = paragraph.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
        return self._style_names.get(style_id.get(qn("w:val")), "") if style_id is not None else ""

    def _paragraph(self, element: Any) -> Block | None:
        runs = _merged(_runs_of(element))
        text = "".join(r.text for r in runs)
        if not text.strip():
            return None
        properties = element.find(qn("w:pPr"))
        style = self._style_name(element)
        level = heading_level(style, properties)
        if level is not None:
            return Block("heading", text, level, runs)
        number = None if properties is None else properties.find(f"{qn('w:numPr')}/{qn('w:numId')}")
        if number is not None and number.get(qn("w:val")) not in (None, "0"):
            depth = properties.find(f"{qn('w:numPr')}/{qn('w:ilvl')}")
            return Block("list_item", text, int(depth.get(qn("w:val")) or 0) if depth is not None else 0, runs)
        if style.lower().startswith("list"):
            return Block("list_item", text, 0, runs)
        if _WRITTEN_LABEL.match(text):
            indent = None if properties is None else properties.find(qn("w:ind"))
            left = int(indent.get(qn("w:left")) or 0) / 20 if indent is not None else 0.0
            return Block("list_item", text, max(0, round(left / _LIST_INDENT_PT) - 1), runs)
        return Block("paragraph", text, None, runs)

    def read(self, container: Any) -> list[Block]:
        """The blocks of a body, a table cell or a block-level box, in order."""
        blocks: list[Block] = []
        for child in container:
            if child.tag == qn("w:p"):
                block = self._paragraph(child)
                if block is not None:
                    blocks.append(block)
            elif child.tag == qn("w:tbl"):
                blocks.extend(self._table(child))
            elif child.tag == qn("w:sdt"):
                content = child.find(qn("w:sdtContent"))
                if content is not None:
                    blocks.extend(self.read(content))
        return blocks

    def _table(self, table: Any) -> list[Block]:
        """One block for each row, its cells' text side by side; a row with no text is
        left out. A table inside a cell follows the row it is in."""
        blocks: list[Block] = []
        for row in table.iter(qn("w:tr")):
            # Only this table's rows: a nested table's are read with the cell they are in.
            if next((a for a in row.iterancestors(qn("w:tbl"))), None) is not table:
                continue
            cells: list[str] = []
            nested: list[Block] = []
            for cell in row.findall(qn("w:tc")):
                inner = self.read(cell)
                cells.append("\n".join(b.text for b in inner if b.kind != "table_row"))
                nested.extend(b for b in inner if b.kind == "table_row")
            if any(c.strip() for c in cells):
                blocks.append(Block("table_row", _CELL_SEPARATOR.join(cells), None, [], cells))
            blocks.extend(nested)
        return blocks


def read_blocks(source: bytes | Path, *, max_bytes: int = MAX_PREVIEW_TEXT_BYTES) -> Blocks:
    """The document's blocks in order, up to ``max_bytes`` of text (UTF-8)."""
    document = Document(io.BytesIO(source) if isinstance(source, bytes) else str(source))
    body = document.element.body
    found = _Reader(document).read(body)
    kept: list[Block] = []
    size = 0
    for block in found:
        size += len(block.text.encode("utf-8"))
        if size > max_bytes:
            return Blocks(kept, truncated=True)
        kept.append(block)
    return Blocks(kept)


__all__ = [
    "MAX_PREVIEW_TEXT_BYTES",
    "Block",
    "Blocks",
    "Run",
    "heading_level",
    "is_on",
    "read_blocks",
    "run_of",
    "style_names",
]

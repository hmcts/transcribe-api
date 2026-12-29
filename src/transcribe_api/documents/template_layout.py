"""A Word template's layout, read before it is filled (DIAAT-547, DIAAT-562, DIAAT-539, D10).

``layout_of(content)`` reads the body of a template .docx into an ordered list of ``LayoutNode`` that say where each
fill-in box (content control) sits, so the decision preview can show which text came from which box, what is missing,
and let the judge edit a box. The filled-file reader of the templates area (``docx_blocks.read_blocks``) cannot:
``fill_template`` strips the content controls, so which text came from which box is lost there. The two read a run and
a heading alike (they share ``docx_blocks.run_of`` and ``heading_level``) and a box's key is the one ``fill_template``
uses (``uploaded_templates._control_key`` over ``_leaf_controls``), so a box and its filling cannot disagree.

What the screen has to match (area 4 §2.2, DIAAT-539 AC 1.1.1): the text, the headings, the order of paragraphs, the
tables, and what each box holds. It does not try to match fonts, page width, headers and footers, images or Word's list
numbering: the download is authoritative.

* A paragraph is a node: ``heading`` when its style is "Heading n" (or "Title") or it has an outline level, else
  ``paragraph``; ``align`` from its own ``w:jc``; ``list`` when it has ``w:numPr`` (a numId of 0 switches numbering
  off). A paragraph with no text and no box is left out, as the filled-file reader does.
* A table is a ``table`` node whose ``rows`` hold cells, each a list of nodes; ``header_rows`` counts the leading rows
  marked ``w:tblHeader``. A cell that merges others is one cell; the span is not recorded.
* A block-level content control is walked into. One that is a box (a leaf with a key) and holds a paragraph is a whole
  box: one node, runs ``[{box: key}]``, formatted like its first paragraph. Its placeholder text is not shown.
* An inline box is ``{box: key}`` in the paragraph's runs. Text runs with the same bold, italic and underline merge;
  a tab is ``\\t``, a line break ``\\n``; a hyperlink contributes its text; field codes (page numbers, and what a field
  displays) are skipped; deleted text is skipped.
* An image or drawing is a node of kind ``unsupported`` with the text "(image)" (the page says
  ``UNSUPPORTED_PART_MESSAGE`` beside it), placed where it was in the paragraph. Headers, footers, text boxes, shapes
  with text, footnotes and comments are not read.

A file with more than ``MAX_LAYOUT_NODES`` nodes raises ``LayoutTooLarge``. The last ``CACHE_SIZE`` answers are kept in
the process, keyed by the file's SHA-256: the nodes are shared between callers and must be treated as read only (the
models are frozen), each caller gets its own list.
"""

from __future__ import annotations

import hashlib
import io
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from docx import Document
from docx.oxml.ns import qn

from transcribe_api.documents.decision_model import (
    UNSUPPORTED_PART_TEXT,
    LayoutAlign,
    LayoutList,
    LayoutNode,
    LayoutRun,
)
from transcribe_api.documents.docx_blocks import Run, heading_level, is_on, run_of, style_names
from transcribe_api.documents.uploaded_templates import TemplateFileError, _control_key, _leaf_controls
from transcribe_api.documents.word_document import WordDocument

MAX_LAYOUT_NODES = 5000
CACHE_SIZE = 8

# Word's w:jc values, the ones that mean the same on a screen as one of four.
_ALIGN: dict[str, LayoutAlign] = {
    "left": "left",
    "start": "left",
    "center": "center",
    "right": "right",
    "end": "right",
    "both": "justify",
    "distribute": "justify",
    "thaiDistribute": "justify",
    "highKashida": "justify",
    "lowKashida": "justify",
    "mediumKashida": "justify",
}

# Run-level wrappers whose runs are part of the line.
_TRANSPARENT = frozenset({qn("w:hyperlink"), qn("w:ins"), qn("w:moveTo"), qn("w:smartTag"), qn("w:customXml")})
# Not part of the text: deleted text, and a simple field (its result is a page number or the like).
_SKIPPED = frozenset({qn("w:del"), qn("w:moveFrom"), qn("w:fldSimple")})
_DRAWN = (qn("w:drawing"), qn("w:pict"), qn("w:object"))


class LayoutTooLarge(ValueError):
    """The template has more than ``MAX_LAYOUT_NODES`` nodes: too much to show (the route answers 422
    ``template_too_large_to_show``)."""


@dataclass(frozen=True)
class _Box:
    key: str


class _Image:
    """An image or drawing in a line, where it was."""


_IMAGE = _Image()

_Item = Run | _Box | _Image
_Ident = Callable[[int], str]


def _top_ident(index: int) -> str:
    return f"n{index}"


def _cell_ident(table: str, row: int, column: int) -> _Ident:
    return lambda index: f"{table}.r{row}.c{column}.p{index}"


class _Reader:
    def __init__(self, document: Any) -> None:
        self._styles = style_names(document)
        # Held for the whole read: the boxes are told apart by the element itself.
        self._leaves = set(_leaf_controls(WordDocument(document=document)))
        self._count = 0
        # Open complex fields (begin without its end yet), across paragraphs: a contents field spans several.
        self._field_depth = 0

    def body(self, body: Any) -> list[LayoutNode]:
        out: list[LayoutNode] = []
        self._walk(body, out, _top_ident)
        return out

    # Nodes ---------------------------------------------------------------------------------------------------------

    def _add(self, out: list[LayoutNode], ident: _Ident, **fields: Any) -> LayoutNode:
        self._count += 1
        if self._count > MAX_LAYOUT_NODES:
            raise LayoutTooLarge(f"The template has more than {MAX_LAYOUT_NODES} parts.")
        node = LayoutNode(id=ident(len(out)), **fields)
        out.append(node)
        return node

    def _walk(self, container: Any, out: list[LayoutNode], ident: _Ident) -> None:
        """The nodes of a body, a table cell or a block-level content control, in order, added to ``out``."""
        for child in container:
            if child.tag == qn("w:p"):
                self._paragraph(child, out, ident)
            elif child.tag == qn("w:tbl"):
                self._table(child, out, ident)
            elif child.tag == qn("w:sdt"):
                self._block_control(child, out, ident)
            elif child.tag == qn("w:customXml"):
                self._walk(child, out, ident)

    def _block_control(self, sdt: Any, out: list[LayoutNode], ident: _Ident) -> None:
        content = sdt.find(qn("w:sdtContent"))
        if content is None:
            return
        key = _control_key(sdt) if sdt in self._leaves else None
        paragraphs = content.findall(qn("w:p"))
        if key is not None and paragraphs and not content.findall(qn("w:tbl")):
            # A whole box: what the fill writes replaces every paragraph in it, so it is one node.
            self._add(out, ident, runs=[LayoutRun(box=key)], **self._format(paragraphs[0]))
            return
        self._walk(content, out, ident)

    def _format(self, paragraph: Any) -> dict[str, Any]:
        """The kind and layout keys of a paragraph: heading level, alignment, list."""
        properties = paragraph.find(qn("w:pPr"))
        style_id = None if properties is None else properties.find(qn("w:pStyle"))
        style = self._styles.get(style_id.get(qn("w:val")), "") if style_id is not None else ""
        level = heading_level(style, properties)
        fields: dict[str, Any] = {"kind": "paragraph" if level is None else "heading", "level": level}
        if properties is None:
            return fields
        justify = properties.find(qn("w:jc"))
        if justify is not None:
            fields["align"] = _ALIGN.get(justify.get(qn("w:val")) or "")
        numbering = properties.find(qn("w:numPr"))
        if numbering is not None:
            number = numbering.find(qn("w:numId"))
            if number is None or number.get(qn("w:val")) != "0":
                depth = numbering.find(qn("w:ilvl"))
                fields["list"] = LayoutList(level=_whole(depth.get(qn("w:val")) if depth is not None else None))
        return fields

    # Paragraphs ----------------------------------------------------------------------------------------------------

    def _paragraph(self, paragraph: Any, out: list[LayoutNode], ident: _Ident) -> None:
        items: list[_Item] = []
        self._inline(paragraph, items)
        fields = self._format(paragraph)
        line: list[_Item] = []
        for item in items:
            if isinstance(item, _Image):
                self._line(line, fields, out, ident)
                line = []
                self._add(out, ident, kind="unsupported", runs=[LayoutRun(text=UNSUPPORTED_PART_TEXT)])
            else:
                line.append(item)
        self._line(line, fields, out, ident)

    def _line(self, items: list[_Item], fields: dict[str, Any], out: list[LayoutNode], ident: _Ident) -> None:
        runs: list[LayoutRun] = []
        pending: Run | None = None  # the text run being built: neighbours with the same format join it
        for item in items:
            if isinstance(item, Run):
                if pending is not None and _same_format(pending, item):
                    pending = Run(pending.text + item.text, item.bold, item.italic, item.underline)
                    continue
                if pending is not None:
                    runs.append(_text_run(pending))
                pending = item
                continue
            if pending is not None:
                runs.append(_text_run(pending))
                pending = None
            if isinstance(item, _Box):
                runs.append(LayoutRun(box=item.key))
        if pending is not None:
            runs.append(_text_run(pending))
        if not runs:
            return
        if all(run.text is not None and not run.text.strip() for run in runs):
            return
        self._add(out, ident, runs=runs, **fields)

    def _inline(self, parent: Any, items: list[_Item]) -> None:
        """The text, boxes and images of a paragraph (or of a wrapper inside one), in order."""
        for child in parent:
            tag = child.tag
            if tag == qn("w:r"):
                self._run(child, items)
            elif tag == qn("w:sdt"):
                content = child.find(qn("w:sdtContent"))
                key = _control_key(child) if child in self._leaves else None
                if key is not None:
                    items.append(_Box(key))
                elif content is not None:
                    self._inline(content, items)
            elif tag in _TRANSPARENT:
                self._inline(child, items)
            # _SKIPPED and everything else (bookmarks, proofing marks, properties) have no text.

    def _run(self, run: Any, items: list[_Item]) -> None:
        in_field = self._field_depth > 0
        for node in run.findall(qn("w:fldChar")):
            kind = node.get(qn("w:fldCharType"))
            if kind == "begin":
                self._field_depth += 1
            elif kind == "end":
                self._field_depth = max(0, self._field_depth - 1)
        if in_field or self._field_depth > 0:
            return
        drawn = [node for tag in _DRAWN for node in run.iter(tag)]
        # A text box is not shown (it is in the download); a picture, shape or object is said to be missing.
        if drawn and next(run.iter(qn("w:txbxContent")), None) is None:
            items.append(_IMAGE)
        found = run_of(run)
        if found is not None:
            items.append(found)

    # Tables --------------------------------------------------------------------------------------------------------

    def _table(self, table: Any, out: list[LayoutNode], ident: _Ident) -> None:
        index = len(out)
        node_id = ident(index)
        rows: list[list[list[LayoutNode]]] = []
        header_rows = 0
        leading = True
        for row_element in _children(table, qn("w:tr")):
            properties = row_element.find(qn("w:trPr"))
            if leading and properties is not None and is_on(properties, "w:tblHeader"):
                header_rows += 1
            else:
                leading = False
            cells: list[list[LayoutNode]] = []
            for column, cell in enumerate(_children(row_element, qn("w:tc"))):
                nodes: list[LayoutNode] = []
                self._walk(cell, nodes, _cell_ident(node_id, len(rows), column))
                cells.append(nodes)
            rows.append(cells)
        self._add(out, ident, kind="table", rows=rows, header_rows=header_rows)


def _children(parent: Any, tag: str) -> Iterator[Any]:
    """The children of ``parent`` with this tag, also those inside a content control around a row or a cell."""
    for child in parent:
        if child.tag == tag:
            yield child
        elif child.tag == qn("w:sdt"):
            content = child.find(qn("w:sdtContent"))
            if content is not None:
                yield from _children(content, tag)


def _same_format(a: Run, b: Run) -> bool:
    return (a.bold, a.italic, a.underline) == (b.bold, b.italic, b.underline)


def _text_run(run: Run) -> LayoutRun:
    return LayoutRun(
        text=run.text,
        bold=True if run.bold else None,
        italic=True if run.italic else None,
        underline=True if run.underline else None,
    )


def _whole(value: str | None) -> int:
    try:
        return max(0, int(value or 0))
    except ValueError:
        return 0


# The answer is worked out once for a file: the preview is asked for again on every change of an answer.
_cache: OrderedDict[str, tuple[LayoutNode, ...] | None] = OrderedDict()
_cache_lock = threading.Lock()


def layout_of(content: bytes) -> list[LayoutNode]:
    """The template's body as ordered layout nodes (see the module's description).

    Raises ``TemplateFileError`` when the file cannot be read as a Word document and ``LayoutTooLarge`` when it has more
    than ``MAX_LAYOUT_NODES`` nodes. The nodes are shared with other callers: do not change them.
    """
    digest = hashlib.sha256(content).hexdigest()
    with _cache_lock:
        if digest in _cache:
            _cache.move_to_end(digest)
            kept = _cache[digest]
            if kept is None:
                raise LayoutTooLarge(f"The template has more than {MAX_LAYOUT_NODES} parts.")
            return list(kept)
    try:
        document = Document(io.BytesIO(content))
    except Exception:
        raise TemplateFileError("The document could not be read.") from None
    try:
        nodes: tuple[LayoutNode, ...] | None = tuple(_Reader(document).body(document.element.body))
    except LayoutTooLarge:
        nodes = None
    with _cache_lock:
        _cache[digest] = nodes
        _cache.move_to_end(digest)
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    if nodes is None:
        raise LayoutTooLarge(f"The template has more than {MAX_LAYOUT_NODES} parts.")
    return list(nodes)


def clear_cache() -> None:
    """Forget every kept layout (for tests)."""
    with _cache_lock:
        _cache.clear()


__all__ = ["CACHE_SIZE", "MAX_LAYOUT_NODES", "LayoutTooLarge", "clear_cache", "layout_of"]

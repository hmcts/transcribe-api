"""The layout of a Word template before it is filled (DIAAT-547, DIAAT-562, DIAAT-539, decision-2-api-layout-reader).

What the screen has to match (DIAAT-539 AC 1.1.1): the text, the headings, the order of paragraphs, the tables and what
each box holds. Not fonts, page width, headers and footers, images or Word's numbering."""

from __future__ import annotations

import base64
import io
import json
import random
import time
from collections import Counter
from xml.sax.saxutils import escape, quoteattr

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from pydantic import ValidationError

from tests.unit.template_docx import JUDGMENT, Sdt, document_text, fill_paragraph, make_template
from transcribe_api.documents import template_layout
from transcribe_api.documents.decision_model import (
    UNSUPPORTED_PART_MESSAGE,
    UNSUPPORTED_PART_TEXT,
    LayoutNode,
    LayoutRun,
)
from transcribe_api.documents.template_layout import MAX_LAYOUT_NODES, LayoutTooLarge, layout_of
from transcribe_api.documents.uploaded_templates import MAX_TEMPLATE_BYTES, TemplateFileError, find_boxes

W = nsdecls("w")


@pytest.fixture(autouse=True)
def _fresh_cache():
    template_layout.clear_cache()
    yield
    template_layout.clear_cache()


# Building a template ------------------------------------------------------------------------------------------------


def r(text: str, *, b: bool = False, i: bool = False, u: bool = False, extra: str = "") -> str:
    props = ("<w:b/>" if b else "") + ("<w:i/>" if i else "") + ('<w:u w:val="single"/>' if u else "")
    rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
    return f'<w:r>{rpr}{extra}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def p(*parts: str, style: str | None = None, ppr: str = "") -> str:
    props = (f"<w:pStyle w:val={quoteattr(style)}/>" if style else "") + ppr
    return f"<w:p {W}>{f'<w:pPr>{props}</w:pPr>' if props else ''}{''.join(parts)}</w:p>"


def box(tag: str | None, text: str = "Click here", *, alias: str | None = None) -> str:
    """An inline box (a content control with runs in it)."""
    props = (f"<w:alias w:val={quoteattr(alias)}/>" if alias else "") + (
        f"<w:tag w:val={quoteattr(tag)}/>" if tag else ""
    )
    return f"<w:sdt><w:sdtPr>{props}</w:sdtPr><w:sdtContent>{r(text)}</w:sdtContent></w:sdt>"


def block_box(tag: str, *paragraphs: str) -> str:
    """A block-level box: a content control holding paragraphs."""
    inner = "".join(paragraphs) or p(r("Click here"))
    return f"<w:sdt {W}><w:sdtPr><w:tag w:val={quoteattr(tag)}/></w:sdtPr><w:sdtContent>{inner}</w:sdtContent></w:sdt>"


def group(*children: str) -> str:
    """A block-level content control that only groups others (no tag of its own)."""
    return f'<w:sdt {W}><w:sdtPr><w:alias w:val="Group"/></w:sdtPr><w:sdtContent>{"".join(children)}</w:sdtContent></w:sdt>'


def tc(*content: str) -> str:
    return f"<w:tc><w:tcPr/>{''.join(content) or p()}</w:tc>"


def tr(*cells: str, header: bool = False) -> str:
    return f"<w:tr>{'<w:trPr><w:tblHeader/></w:trPr>' if header else ''}{''.join(cells)}</w:tr>"


def tbl(*rows: str) -> str:
    return f"<w:tbl {W}><w:tblPr/><w:tblGrid/>{''.join(rows)}</w:tbl>"


def docx_of(*body: str, header: str | None = None) -> bytes:
    """A .docx whose body is exactly this XML."""
    document = Document()
    end = document.element.body.find(qn("w:sectPr"))
    for xml in body:
        end.addprevious(parse_xml(xml))
    if header is not None:
        document.sections[0].header.paragraphs[0]._p.append(parse_xml(header))
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def boxes_in(nodes: list[LayoutNode]) -> Counter[str]:
    """How many times each box key appears in the layout, inside tables and cells too."""
    found: Counter[str] = Counter()
    for node in nodes:
        found.update(run.box for run in node.runs if run.box is not None)
        for row in node.rows or []:
            for cell in row:
                found.update(boxes_in(cell))
    return found


def expect_box_counts_match(content: bytes) -> Counter[str]:
    layout = boxes_in(layout_of(content))
    listed = {b.key: b.count for b in find_boxes(content)}
    assert set(layout) == set(listed)
    assert dict(layout) == listed
    return layout


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


# Paragraphs, runs and boxes ------------------------------------------------------------------------------------------


def test_the_judgment_template_is_its_paragraphs_in_order_with_each_box_in_its_place():
    layout = layout_of(make_template(JUDGMENT))

    assert [n.id for n in layout] == [f"n{i}" for i in range(len(JUDGMENT))]
    assert [n.kind for n in layout] == ["paragraph"] * len(JUDGMENT)
    assert layout[0].runs == [LayoutRun(text="Jurisdiction: "), LayoutRun(box="Jurisdiction")]
    assert layout[3].text == "{Party1} ({Party1Title})"
    assert layout[5].text == "For the {Party2Title}: {Party2Rep}"
    assert layout[6].runs == [LayoutRun(box="JudgmentText")]
    assert layout[7].text == "© Crown copyright {Year}"
    expect_box_counts_match(make_template(JUDGMENT))


def test_every_box_find_boxes_lists_is_in_the_layout_as_many_times_as_it_is_in_the_file():
    # One box of each kind the fields of a template map to, some of them twice (a name printed in several places).
    kinds = ["text", "dropdown", "date"]
    names = [
        "Reference",
        "HearingDate",
        "Claimants",
        "AppealOutcome",
        "Countries",
        "LegalIssues",
        "Reasons",
        "Dictated",
        "SameAsReference",
        "BenchNotes.Summary",
        "Number",
        "YesNo",
    ]
    paragraphs: list[list[str | Sdt]] = []
    for n, name in enumerate(names):
        kind = kinds[n % 3]
        options = ["One", "Two"] if kind == "dropdown" else []
        paragraphs.append([f"{name}: ", Sdt(name, kind=kind, options=options)])
    paragraphs.append(
        ["Again: ", Sdt("Reference"), " and ", Sdt("Reference"), " and ", Sdt("Reasons", alias="Reasons")]
    )
    content = make_template(paragraphs)

    counts = expect_box_counts_match(content)

    assert counts["Reference"] == 3
    assert counts["Reasons"] == 2
    assert sum(counts.values()) == len(names) + 3


def test_a_box_known_by_its_title_alone_has_that_key_as_the_fill_uses_it():
    content = make_template([["Name: ", Sdt(None, alias="Judge name")]])

    assert layout_of(content)[0].runs[1] == LayoutRun(box="Judge name")
    expect_box_counts_match(content)


def test_adjacent_runs_with_the_same_format_are_one_run_and_a_change_of_format_starts_another():
    content = docx_of(
        p(r("Hello "), r("wor"), r("ld", b=True), r(" and "), r("more ", b=True), r("bold", b=True, i=True), r("!"))
    )

    (node,) = layout_of(content)

    assert node.runs == [
        LayoutRun(text="Hello wor"),
        LayoutRun(text="ld", bold=True),
        LayoutRun(text=" and "),
        LayoutRun(text="more ", bold=True),
        LayoutRun(text="bold", bold=True, italic=True),
        LayoutRun(text="!"),
    ]


def test_formatting_is_bold_italic_and_underline_only_where_it_is_on():
    content = docx_of(p(r("plain "), r("b", b=True), r("i", i=True), r("u", u=True), r("all", b=True, i=True, u=True)))

    (node,) = layout_of(content)

    assert [(x.text, x.bold, x.italic, x.underline) for x in node.runs] == [
        ("plain ", None, None, None),
        ("b", True, None, None),
        ("i", None, True, None),
        ("u", None, None, True),
        ("all", True, True, True),
    ]


def test_runs_with_the_same_format_merge_across_a_hyperlink_and_a_box_ends_the_merge():
    content = docx_of(
        p(
            r("See "),
            f'<w:hyperlink w:anchor="x">{r("the rules")}</w:hyperlink>',
            r(" now: "),
            box("Reference"),
            r(" and "),
            r("then"),
        )
    )

    (node,) = layout_of(content)

    assert node.runs == [LayoutRun(text="See the rules now: "), LayoutRun(box="Reference"), LayoutRun(text=" and then")]


def test_a_tab_is_a_tab_and_a_line_break_is_a_newline_and_a_page_break_is_nothing():
    content = docx_of(
        p('<w:r><w:t>A</w:t><w:tab/><w:t>B</w:t><w:br/><w:t>C</w:t><w:br w:type="page"/><w:t>D</w:t></w:r>')
    )

    (node,) = layout_of(content)

    assert node.text == "A\tB\nCD"


def test_field_codes_deleted_text_and_hidden_text_are_not_shown():
    complex_field = (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        "<w:r><w:t>7</w:t></w:r>"
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )
    simple_field = '<w:fldSimple w:instr=" NUMPAGES "><w:r><w:t>9</w:t></w:r></w:fldSimple>'
    deleted = '<w:del w:id="1" w:author="a"><w:r><w:delText>gone</w:delText></w:r></w:del>'
    inserted = f'<w:ins w:id="2" w:author="a">{r("added")}</w:ins>'
    hidden = "<w:r><w:rPr><w:vanish/></w:rPr><w:t>secret</w:t></w:r>"
    content = docx_of(p(r("Page "), complex_field, r(" of "), simple_field, deleted, inserted, hidden, r(".")))

    (node,) = layout_of(content)

    assert node.text == "Page  of added."


def test_a_field_that_spans_paragraphs_hides_what_it_shows_and_the_text_after_it_comes_back():
    content = docx_of(
        p(r("Contents"), '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> TOC </w:instrText></w:r>'),
        p(r("Entry one")),
        p(r("Entry two"), '<w:r><w:fldChar w:fldCharType="end"/></w:r>'),
        p(r("After")),
    )

    assert [n.text for n in layout_of(content)] == ["Contents", "After"]


def test_a_paragraph_with_no_text_and_no_box_is_left_out_and_order_is_kept():
    content = docx_of(p(r("First")), p(), p(r("   ")), p("<w:r><w:tab/></w:r>"), p(box("Only")), p(r("Last")))

    layout = layout_of(content)

    assert [n.text for n in layout] == ["First", "{Only}", "Last"]
    assert [n.id for n in layout] == ["n0", "n1", "n2"]


def test_headings_come_from_the_style_a_title_or_an_outline_level_and_carry_their_level():
    content = docx_of(
        p(r("Title text"), style="Title"),
        p(r("One"), style="Heading1"),
        p(r("Three"), style="Heading3"),
        p(r("Outline two"), ppr='<w:outlineLvl w:val="1"/>'),
        p(r("Body"), ppr='<w:outlineLvl w:val="9"/>'),
        p(r("Plain")),
    )

    layout = layout_of(content)

    assert [(n.kind, n.level) for n in layout] == [
        ("heading", 1),
        ("heading", 1),
        ("heading", 3),
        ("heading", 2),
        ("paragraph", None),
        ("paragraph", None),
    ]


def test_alignment_is_taken_from_the_paragraph_and_left_out_when_it_has_none():
    content = docx_of(
        p(r("a"), ppr='<w:jc w:val="center"/>'),
        p(r("b"), ppr='<w:jc w:val="right"/>'),
        p(r("c"), ppr='<w:jc w:val="both"/>'),
        p(r("d"), ppr='<w:jc w:val="start"/>'),
        p(r("e")),
    )

    assert [n.align for n in layout_of(content)] == ["center", "right", "justify", "left", None]


def test_a_list_paragraph_says_it_is_one_with_its_level_and_numbers_are_not_worked_out():
    content = docx_of(
        p(r("item"), ppr='<w:numPr><w:ilvl w:val="1"/><w:numId w:val="3"/></w:numPr>'),
        p(r("item zero"), ppr='<w:numPr><w:numId w:val="3"/></w:numPr>'),
        p(r("numbering off"), ppr='<w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr>'),
        p(r("(a) typed label")),
    )

    layout = layout_of(content)

    assert [n.list.level if n.list else None for n in layout] == [1, 0, None, None]
    assert [n.text for n in layout] == ["item", "item zero", "numbering off", "(a) typed label"]


# Block-level boxes ----------------------------------------------------------------------------------------------------


def test_a_block_level_box_with_one_paragraph_is_a_whole_box_node_without_its_placeholder():
    content = docx_of(
        p(r("Before")),
        block_box("Reasons", p(r("Type the reasons here"), ppr='<w:jc w:val="both"/>')),
        p(r("After")),
    )

    layout = layout_of(content)

    assert [n.runs for n in layout] == [
        [LayoutRun(text="Before")],
        [LayoutRun(box="Reasons")],
        [LayoutRun(text="After")],
    ]
    assert layout[1].align == "justify"
    expect_box_counts_match(content)


def test_a_whole_box_in_a_heading_paragraph_is_a_heading():
    content = docx_of(block_box("Title", p(r("Title here"), style="Heading2")))

    (node,) = layout_of(content)

    assert (node.kind, node.level, node.runs) == ("heading", 2, [LayoutRun(box="Title")])


def test_a_block_level_box_with_several_paragraphs_is_still_one_box_in_the_layout():
    content = docx_of(block_box("Reasons", p(r("Line one")), p(r("Line two")), p(r("Line three"))), p(r("End")))

    layout = layout_of(content)

    assert [n.text for n in layout] == ["{Reasons}", "End"]
    expect_box_counts_match(content)


def test_a_content_control_that_only_groups_others_is_walked_into():
    content = docx_of(
        p(r("Top")),
        group(p(r("Inside the group ")), block_box("Outcome", p(r("Outcome here"))), p(r("Name "), box("Name"))),
        p(r("Bottom")),
    )

    layout = layout_of(content)

    assert [n.text for n in layout] == ["Top", "Inside the group ", "{Outcome}", "Name {Name}", "Bottom"]
    assert [n.id for n in layout] == ["n0", "n1", "n2", "n3", "n4"]
    expect_box_counts_match(content)


def test_boxes_nested_in_controls_nested_in_controls_are_all_found_once():
    inner_group = group(p(box("A"), r(" "), box("B")), group(p(box("C"))))
    content = docx_of(group(group(inner_group)), p(box("A")))

    layout = layout_of(content)

    assert [n.text for n in layout] == ["{A} {B}", "{C}", "{A}"]
    assert expect_box_counts_match(content) == Counter({"A": 2, "B": 1, "C": 1})


def test_an_inline_control_that_has_no_key_is_shown_as_its_own_text():
    content = docx_of(p(r("Name: "), box(None, "Placeholder")))

    (node,) = layout_of(content)

    assert node.runs == [LayoutRun(text="Name: Placeholder")]


# Tables ----------------------------------------------------------------------------------------------------------------


def test_a_two_column_table_holds_its_cells_as_lists_of_nodes_with_stable_ids():
    content = docx_of(
        p(r("Before")),
        tbl(
            tr(tc(p(r("Name"))), tc(p(box("Name"))), header=False),
            tr(tc(p(r("Date"))), tc(p(box("Date")), p(r("second line")))),
        ),
        p(r("After")),
    )

    before, table, after = layout_of(content)

    assert (before.id, table.id, after.id) == ("n0", "n1", "n2")
    assert table.kind == "table"
    assert table.header_rows == 0
    assert table.runs == []
    assert table.rows is not None
    assert [[[n.text for n in cell] for cell in row] for row in table.rows] == [
        [["Name"], ["{Name}"]],
        [["Date"], ["{Date}", "second line"]],
    ]
    assert [[[n.id for n in cell] for cell in row] for row in table.rows] == [
        [["n1.r0.c0.p0"], ["n1.r0.c1.p0"]],
        [["n1.r1.c0.p0"], ["n1.r1.c1.p0", "n1.r1.c1.p1"]],
    ]
    expect_box_counts_match(content)


def test_header_rows_are_the_leading_rows_marked_as_header_rows_only():
    content = docx_of(
        tbl(
            tr(tc(p(r("H1"))), tc(p(r("H2"))), header=True),
            tr(tc(p(r("sub"))), tc(p(r("head"))), header=True),
            tr(tc(p(r("a"))), tc(p(r("b")))),
            tr(tc(p(r("c"))), tc(p(r("d"))), header=True),
        ),
        tbl(tr(tc(p(r("x"))), tc(p(r("y"))))),
    )

    data_table, layout_table = layout_of(content)

    assert data_table.header_rows == 2
    assert layout_table.header_rows == 0


def test_a_table_inside_a_cell_and_a_box_inside_it_are_found_and_numbered_by_their_place():
    content = docx_of(
        tbl(
            tr(
                tc(p(r("outer")), tbl(tr(tc(p(box("Deep"))), tc(p(r("beside")))))),
                tc(block_box("Cell", p(r("x")))),
            )
        ),
        p(box("Deep")),
    )

    table, after = layout_of(content)

    outer_cell = table.rows[0][0]
    assert [n.id for n in outer_cell] == ["n0.r0.c0.p0", "n0.r0.c0.p1"]
    nested = outer_cell[1]
    assert nested.kind == "table"
    assert nested.rows[0][0][0].id == "n0.r0.c0.p1.r0.c0.p0"
    assert table.rows[0][1][0].runs == [LayoutRun(box="Cell")]
    assert after.id == "n1"
    assert expect_box_counts_match(content) == Counter({"Deep": 2, "Cell": 1})


def test_a_control_around_a_row_or_a_cell_does_not_hide_its_table():
    row_control = f"<w:sdt><w:sdtPr/><w:sdtContent>{tr(tc(p(r('inside'))), tc(p(box('K'))))}</w:sdtContent></w:sdt>"
    cell_control = f"<w:sdt><w:sdtPr/><w:sdtContent>{tc(p(r('cell')))}</w:sdtContent></w:sdt>"
    content = docx_of(tbl(row_control, tr(cell_control, tc(p(r("plain")))), tr(tc(p(r("last"))))))

    (table,) = layout_of(content)

    assert [[[n.text for n in cell] for cell in row] for row in table.rows] == [
        [["inside"], ["{K}"]],
        [["cell"], ["plain"]],
        [["last"]],
    ]


def test_a_table_with_empty_cells_keeps_its_shape():
    content = docx_of(tbl(tr(tc(), tc(p(r("x")))), tr(tc(), tc())))

    (table,) = layout_of(content)

    assert [[len(cell) for cell in row] for row in table.rows] == [[0, 1], [0, 0]]


# Parts that are not shown ----------------------------------------------------------------------------------------------


def test_an_image_is_an_unsupported_node_where_it_was_and_the_text_around_it_stays():
    document = Document()
    document.add_paragraph("Before the picture")
    document.add_picture(io.BytesIO(PNG))
    document.add_paragraph("After the picture")
    paragraph = document.add_paragraph("Text ")
    paragraph.add_run().add_picture(io.BytesIO(PNG))
    paragraph.add_run(" and more")
    out = io.BytesIO()
    document.save(out)

    layout = layout_of(out.getvalue())

    assert [(n.kind, n.text) for n in layout] == [
        ("paragraph", "Before the picture"),
        ("unsupported", UNSUPPORTED_PART_TEXT),
        ("paragraph", "After the picture"),
        ("paragraph", "Text "),
        ("unsupported", UNSUPPORTED_PART_TEXT),
        ("paragraph", " and more"),
    ]
    assert [n.id for n in layout] == [f"n{i}" for i in range(6)]
    assert UNSUPPORTED_PART_TEXT == "(image)"
    assert UNSUPPORTED_PART_MESSAGE == "This part of the Word file isn't shown here. It is in the download."


def test_a_file_with_an_image_a_header_a_footer_and_a_text_box_does_not_raise_and_shows_only_the_body():
    document = Document()
    document.sections[0].header.paragraphs[0].text = "Header words"
    document.sections[0].footer.paragraphs[0].text = "Footer words"
    document.add_paragraph("Body text")
    document.add_picture(io.BytesIO(PNG))
    text_box = (
        f'<w:p {W}><w:r><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        '<mc:Choice Requires="wps"><w:drawing><wps:txbx xmlns:wps="http://schemas.microsoft.com/office/word/2010/'
        'wordprocessingShape"><w:txbxContent><w:p><w:r><w:t>Inside the text box</w:t></w:r></w:p></w:txbxContent>'
        "</wps:txbx></w:drawing></mc:Choice></mc:AlternateContent></w:r></w:p>"
    )
    document.element.body.find(qn("w:sectPr")).addprevious(parse_xml(text_box))
    document.add_paragraph("Last")
    out = io.BytesIO()
    document.save(out)

    layout = layout_of(out.getvalue())

    assert [(n.kind, n.text) for n in layout] == [
        ("paragraph", "Body text"),
        ("unsupported", "(image)"),
        ("paragraph", "Last"),
    ]
    assert "Inside the text box" not in json.dumps([n.model_dump(mode="json") for n in layout])


def test_a_box_in_a_header_is_in_the_box_list_and_not_in_the_layout_which_reads_the_body_only():
    content = make_template([["Body ", Sdt("InBody")]], header=["Header ", Sdt("InHeader")])

    layout = boxes_in(layout_of(content))

    assert layout == Counter({"InBody": 1})
    assert {b.key for b in find_boxes(content)} == {"InBody", "InHeader"}


# Size, the cache and ids ---------------------------------------------------------------------------------------------


def test_more_than_the_limit_of_nodes_raises_and_exactly_the_limit_does_not():
    at_limit = docx_of(*[p(r(f"line {n}")) for n in range(MAX_LAYOUT_NODES)])
    over = docx_of(*[p(r(f"line {n}")) for n in range(MAX_LAYOUT_NODES + 1)])

    assert len(layout_of(at_limit)) == MAX_LAYOUT_NODES
    with pytest.raises(LayoutTooLarge):
        layout_of(over)


def test_nodes_inside_tables_count_towards_the_limit():
    rows = [tr(tc(p(r(f"a{n}"))), tc(p(r(f"b{n}")))) for n in range(MAX_LAYOUT_NODES // 2)]
    content = docx_of(tbl(*rows))  # 1 table + 2 nodes per row, over the limit

    with pytest.raises(LayoutTooLarge):
        layout_of(content)


def test_a_too_large_answer_is_kept_too_and_raises_again_without_reading_the_file_again(monkeypatch):
    over = docx_of(*[p(r("x")) for _ in range(MAX_LAYOUT_NODES + 1)])
    with pytest.raises(LayoutTooLarge):
        layout_of(over)
    monkeypatch.setattr(template_layout, "Document", lambda *_: pytest.fail("the file was read again"))

    with pytest.raises(LayoutTooLarge):
        layout_of(over)


def test_two_reads_of_a_file_give_the_same_layout_and_the_same_ids_even_without_the_cache():
    content = docx_of(p(r("a")), tbl(tr(tc(p(r("x"))), tc(p(box("K"))))), p(r("b")))

    first = layout_of(content)
    template_layout.clear_cache()
    second = layout_of(content)

    assert [n.model_dump() for n in first] == [n.model_dump() for n in second]
    assert first[1].rows[0][1][0].id == "n1.r0.c1.p0"


def test_the_cache_gives_every_caller_its_own_list_of_the_same_nodes(monkeypatch):
    content = make_template(JUDGMENT)
    first = layout_of(content)
    first.pop()
    first.append(LayoutNode(id="x", kind="notice"))
    reads = []
    real = template_layout.Document
    monkeypatch.setattr(template_layout, "Document", lambda *a: reads.append(1) or real(*a))

    second = layout_of(content)

    assert reads == []
    assert len(second) == len(JUDGMENT)
    assert second[-1].id == f"n{len(JUDGMENT) - 1}"
    with pytest.raises(ValidationError):
        second[0].id = "changed"


def test_the_last_eight_layouts_are_kept_and_the_oldest_goes_first(monkeypatch):
    files = [make_template([[f"Template {n} ", Sdt(f"Box{n}")]]) for n in range(9)]
    reads = []
    real = template_layout.Document
    monkeypatch.setattr(template_layout, "Document", lambda *a: reads.append(1) or real(*a))

    for content in files[:8]:
        layout_of(content)
    assert len(reads) == 8
    layout_of(files[0])  # still kept, and now the newest
    assert len(reads) == 8
    layout_of(files[8])  # the ninth pushes out the oldest: files[1]
    assert len(reads) == 9
    layout_of(files[0])
    assert len(reads) == 9
    layout_of(files[1])
    assert len(reads) == 10
    assert len(template_layout._cache) == template_layout.CACHE_SIZE == 8


def test_a_file_that_is_not_a_word_document_is_a_template_file_error_and_is_not_kept():
    with pytest.raises(TemplateFileError):
        layout_of(b"this is not a zip file")
    with pytest.raises(TemplateFileError):
        layout_of(b"")

    assert len(template_layout._cache) == 0


def test_a_template_of_the_largest_size_is_read_within_two_seconds():
    rng = random.Random(547)
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 "
    paragraphs = ["".join(rng.choices(alphabet, k=480)) for _ in range(MAX_LAYOUT_NODES - 100)]
    # A table, bold runs and boxes among the paragraphs, as a real template has.
    document = Document()
    for n, text in enumerate(paragraphs):
        document.add_paragraph(text)
        if n % 500 == 0:
            fill_paragraph(document.add_paragraph(), ["Box: ", Sdt(f"Box{n}")])
    out = io.BytesIO()
    document.save(out)
    content = out.getvalue()
    assert 1_000_000 < len(content) <= MAX_TEMPLATE_BYTES, len(content)

    started = time.perf_counter()
    layout = layout_of(content)
    elapsed = time.perf_counter() - started

    assert len(layout) == len(document.paragraphs)
    assert elapsed < 2, f"took {elapsed:.2f} s"
    expect_box_counts_match(content)


# The model -------------------------------------------------------------------------------------------------------------


def test_the_wire_shape_has_no_nulls_and_a_list_is_called_list():
    content = docx_of(
        p(r("Intro"), r(" bold", b=True)),
        p(r("item"), ppr='<w:numPr><w:ilvl w:val="2"/><w:numId w:val="1"/></w:numPr>'),
        tbl(tr(tc(p(box("K"))), header=True)),
    )

    wire = [n.model_dump(mode="json", by_alias=True) for n in layout_of(content)]

    assert wire[0] == {"id": "n0", "kind": "paragraph", "runs": [{"text": "Intro"}, {"text": " bold", "bold": True}]}
    assert wire[1] == {"id": "n1", "kind": "paragraph", "list": {"level": 2}, "runs": [{"text": "item"}]}
    assert wire[2] == {
        "id": "n2",
        "kind": "table",
        "runs": [],
        "rows": [[[{"id": "n2.r0.c0.p0", "kind": "paragraph", "runs": [{"box": "K"}]}]]],
        "header_rows": 1,
    }
    assert "null" not in json.dumps(wire)


def test_a_run_is_text_or_a_box_and_a_box_has_no_formatting():
    with pytest.raises(ValidationError):
        LayoutRun()
    with pytest.raises(ValidationError):
        LayoutRun(text="a", box="b")
    with pytest.raises(ValidationError):
        LayoutRun(box="b", bold=True)
    assert LayoutRun(text="").text == ""


def test_the_text_of_the_filled_file_and_the_layout_agree_for_a_template_without_boxes():
    content = docx_of(p(r("One ", b=True), r("two")), tbl(tr(tc(p(r("cell"))))), p(r("Three")))

    assert document_text(content) == ["One two", "cell", "Three"]
    assert [n.text for n in layout_of(content)] == ["One two", "", "Three"]

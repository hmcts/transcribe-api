"""DIAAT-344: a Word template uploaded in the admin area, its boxes, the fields linked to
them, and the document a judge's values make from it (documents/uploaded_templates.py)."""

from __future__ import annotations

import io
import re
import struct
import zipfile
import zlib

import pytest
from docx import Document
from docx.enum.text import WD_BREAK
from docx.oxml import parse_xml

from tests.unit.template_docx import (
    JUDGMENT,
    Sdt,
    _sdt_xml,
    content_controls,
    document_text,
    header_part,
    make_template,
    replace_part,
    with_part,
)
from transcribe_api.documents import content_lists as cl
from transcribe_api.documents import docx_blocks
from transcribe_api.documents import uploaded_templates as t

# The file -------------------------------------------------------------------------


def test_a_plain_word_document_is_accepted():
    t.check_template_file(make_template(JUDGMENT))


@pytest.mark.parametrize(
    ("data", "says"),
    [
        (b"", "empty"),
        (b"%PDF-1.7 not a zip", "not a Word document"),
        (b"x" * (t.MAX_TEMPLATE_BYTES + 1), "larger than 2 MB"),
    ],
    ids=["empty", "not-a-docx", "too-large"],
)
def test_a_file_that_is_not_a_usable_docx_is_refused(data, says):
    with pytest.raises(t.TemplateFileError, match=says):
        t.check_template_file(data)


def test_macros_and_embedded_objects_are_refused():
    template = make_template(JUDGMENT)
    for part in ("word/vbaProject.bin", "word/embeddings/oleObject1.bin", "word/activeX/activeX1.xml"):
        with pytest.raises(t.TemplateFileError, match="macros"):
            t.check_template_file(with_part(template, part, b"x"))


def test_a_macro_enabled_document_is_refused():
    macro_enabled = replace_part(
        make_template(JUDGMENT),
        "[Content_Types].xml",
        lambda xml: xml.replace(b"document.main+xml", b"document.macroEnabled.main+xml"),
    )
    with pytest.raises(t.TemplateFileError, match="macro-enabled"):
        t.check_template_file(macro_enabled)


@pytest.mark.parametrize(
    ("target", "refused"),
    [
        ("https://example.test/tracker.png", True),
        ("file:///\\\\server\\share\\x.png", True),
        ("cid:image002.png@01DB", False),
    ],
    ids=["web-image", "network-share", "pasted-from-email"],
)
def test_an_external_link_word_would_fetch_is_refused(target, refused):
    rel = (
        '<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"'
        f' Target="{target}" TargetMode="External"/></Relationships>'
    ).encode()
    linked = replace_part(
        make_template(JUDGMENT), "word/_rels/document.xml.rels", lambda xml: xml.replace(b"</Relationships>", rel)
    )
    if refused:
        with pytest.raises(t.TemplateFileError, match="external file"):
            t.check_template_file(linked)
    else:
        t.check_template_file(linked)


def _simple(instr: str) -> str:
    quoted = instr.replace('"', "&quot;")
    return f'<w:p><w:fldSimple w:instr="{quoted}"><w:r><w:t>x</w:t></w:r></w:fldSimple></w:p>'


def _complex(*parts: str, inner: str = "") -> str:
    """A field whose instruction is split over runs; ``inner`` a nested field's runs."""
    runs = "".join(f'<w:r><w:instrText xml:space="preserve">{p}</w:instrText></w:r>' for p in parts)
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f"{runs}{inner}"
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>x</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


def _with_body_xml(xml: str, data: bytes | None = None) -> bytes:
    return replace_part(
        data or make_template(JUDGMENT),
        "word/document.xml",
        lambda doc: doc.replace(b"<w:sectPr", xml.encode() + b"<w:sectPr", 1),
    )


@pytest.mark.parametrize(
    ("xml", "field"),
    [
        (_simple(' INCLUDEPICTURE "https://example.test/x.png" \\d '), "INCLUDEPICTURE"),
        (f"<w:p>{_complex(' INCLUDE', 'TEXT &quot;\\\\server\\share\\a.docx&quot; ')}</w:p>", "INCLUDETEXT"),
        (_simple(' includepicture "https://example.test/x.png" '), "INCLUDEPICTURE"),
        (
            f"<w:p>{_complex(' IF 1 = 1 ', inner=_complex(' LINK Excel.Sheet.12 &quot;https://x/y.xlsx&quot; '))}</w:p>",
            "LINK",
        ),
        (_simple(' DDEAUTO cmd "/c calc" '), "DDEAUTO"),
    ],
    ids=["simple", "split-complex", "lower-case", "nested", "dde"],
)
def test_a_field_that_fetches_content_is_refused(xml, field):
    with pytest.raises(t.TemplateFileError, match=f"has a {field} field"):
        t.check_template_file(_with_body_xml(xml))


def test_a_fetching_field_in_the_header_is_refused_too():
    data = make_template(JUDGMENT, header=["Case Number: ", Sdt("Reference")])
    part = header_part(data)
    data = replace_part(
        data,
        part,
        lambda xml: xml.replace(b"</w:hdr>", _simple(" INCLUDEPICTURE https://x/y.png ").encode() + b"</w:hdr>"),
    )
    with pytest.raises(t.TemplateFileError, match="INCLUDEPICTURE"):
        t.check_template_file(data)


def test_fields_that_fetch_nothing_are_fine():
    xml = (
        _simple(" PAGE ")
        + f"<w:p>{_complex(' MERGEFIELD ', 'Name ')}</w:p>"
        + _simple(' HYPERLINK "https://www.gov.uk" ')
    )
    t.check_template_file(_with_body_xml(xml))


# The boxes ------------------------------------------------------------------------


def test_the_boxes_are_found_by_tag_once_each_with_their_title_and_options():
    boxes = t.find_boxes(make_template(JUDGMENT, header=["Case Number: ", Sdt("Reference")]))
    by_key = {b.key: b for b in boxes}
    assert [b.key for b in boxes] == [
        "Jurisdiction",
        "Reference",
        "HearingDate",
        "Party1",
        "Party1Title",
        "Party2",
        "Party2Title",
        "Party2Rep",
        "JudgmentText",
        "Year",
    ]
    assert by_key["Party1"].label == "Party1Name"  # the title, matched by its tag
    assert by_key["Reference"].count == 2  # in the body and the header
    assert by_key["Party2Title"].count == 2
    # Word's "Choose an item." is a prompt, not an option.
    assert (by_key["Party1Title"].kind, by_key["Party1Title"].options) == ("dropdown", ["Claimant", "Respondent"])
    assert by_key["HearingDate"].kind == "date"


@pytest.mark.parametrize(
    ("paragraphs", "says"),
    [
        ([["Plain text, no boxes"]], "no fill-in boxes"),
        ([[Sdt(None, placeholder="Party name")]], "no tag or title (it shows “Party name”)"),
        ([[Sdt("Party", kind="dropdown", options=["A"])], [Sdt("Party")]], "both a dropdown and a text"),
        ([[Sdt("Signature", kind="picture")]], "picture or tick box"),
        ([[Sdt("Agreed", kind="checkbox")]], "picture or tick box"),
    ],
    ids=["no-boxes", "untagged", "conflicting-kinds", "picture", "tick-box"],
)
def test_a_box_that_cannot_be_used_is_named(paragraphs, says):
    with pytest.raises(t.TemplateFileError, match=re.escape(says)):
        t.find_boxes(make_template(paragraphs))


_CELL = "<w:tc><w:p><w:r><w:t>Claimant</w:t></w:r></w:p></w:tc>"


def _table(rows: str) -> str:
    return f'<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="2000"/></w:tblGrid>{rows}</w:tbl>'


def _box(content: str) -> str:
    return f'<w:sdt><w:sdtPr><w:tag w:val="Parties"/></w:sdtPr><w:sdtContent>{content}</w:sdtContent></w:sdt>'


@pytest.mark.parametrize(
    ("xml", "says"),
    [
        (_box(_table(f"<w:tr>{_CELL}</w:tr>")) + "<w:p/>", "holds a table, row or cell"),
        (_table(_box(f"<w:tr>{_CELL}</w:tr>")) + "<w:p/>", "holds a table, row or cell"),
        (_table(f"<w:tr>{_box(_CELL)}</w:tr>") + "<w:p/>", "holds a table, row or cell"),
        (_box("<w:bookmarkStart w:id='0' w:name='b'/><w:bookmarkEnd w:id='0'/>") + "<w:p/>", "has no text"),
    ],
    ids=["table", "row", "cell", "no-text"],
)
def test_a_box_benchnotes_could_not_fill_is_refused_at_upload(xml, says):
    """The value would never reach the document: the placeholder would stay."""
    data = _with_body_xml(xml, make_template([[Sdt("JudgmentText")]]))
    t.check_template_file(data)
    with pytest.raises(t.TemplateFileError, match=f"“Parties” {says}"):
        t.find_boxes(data)


def test_a_box_inside_a_table_cell_is_filled(tmp_path):
    data = _with_body_xml(
        _table(f"<w:tr><w:tc><w:p><w:r><w:t>For: </w:t></w:r>{_box('<w:r><w:t>x</w:t></w:r>')}</w:p></w:tc></w:tr>")
        + "<w:p/>",
        make_template([[Sdt("JudgmentText")]]),
    )
    assert [b.key for b in t.find_boxes(data)] == ["JudgmentText", "Parties"]
    output = t.fill_template(data, {"JudgmentText": "Granted.", "Parties": "Ms A"}, tmp_path / "out.docx")
    assert "For: Ms A" in document_text(output.read_bytes())


def test_each_box_gets_a_field_the_admin_can_change():
    fields = {f.tag: f for f in map(t.propose_field, t.find_boxes(make_template(JUDGMENT)))}
    assert (fields["Reference"].type, fields["Reference"].label, fields["Reference"].required) == (
        "text",
        "Reference",
        True,
    )
    assert (fields["Party1Title"].type, fields["Party1Title"].options) == ("dropdown", ["Claimant", "Respondent"])
    assert fields["HearingDate"].type == "date"
    assert fields["JudgmentText"].type == "dictated"
    # Written text of what BenchNotes knows, which the admin can add to.
    assert (fields["Jurisdiction"].type, fields["Jurisdiction"].rules[0].text) == ("written", "{{Jurisdiction}}")
    assert (fields["Year"].type, fields["Year"].rules[0].text) == ("written", "{{Year}}")
    assert not (fields["JudgmentText"].required or fields["Year"].required)  # the judge is not asked


@pytest.mark.parametrize(
    ("tag", "judge"),
    [
        ("Judge", True),
        ("JudgeName", True),
        ("Judge's name", True),
        ("Name of Judge", True),
        ("Judge1", True),
        ("Judge1Name", True),
        ("Judge2", False),  # another member of the panel, not the signed-in judge
        ("Judge2Name", False),
        ("JudgeTitle", False),
        ("Judgment", False),
        ("JudgementDate", False),
    ],
)
def test_a_box_for_the_first_judges_name_starts_with_the_signed_in_judges(tag, judge):
    """DIAAT-438: proposed as "Judge's name"; the admin can change it."""
    (field,) = map(t.propose_field, t.find_boxes(make_template([[Sdt(tag)]])))
    assert (field.type, field.prefill) == ("text", "judge_name" if judge else None)


def test_a_dropdown_or_date_for_the_judge_is_not_given_their_name():
    data = make_template([[Sdt("Judge", kind="dropdown", options=["A", "B"])], [Sdt("Judge1", kind="date")]])
    assert [f.prefill for f in map(t.propose_field, t.find_boxes(data))] == [None, None]


# The fields -----------------------------------------------------------------------


def _proposed():
    boxes = t.find_boxes(make_template(JUDGMENT))
    return boxes, [t.propose_field(b) for b in boxes]


def test_proposed_fields_can_be_saved_as_they_are():
    assert t.field_problems(*_proposed()) == []


def test_a_box_with_no_field_is_named():
    boxes, fields = _proposed()
    problems = t.field_problems(boxes, [f for f in fields if f.tag != "Party2Rep"])
    assert problems == ["The box “Party2Rep” (Party2Rep) has no field linked to it."]


def test_a_field_cannot_be_added():
    boxes, fields = _proposed()
    extra = t.TemplateField(tag="Costs", label="Costs awarded")
    assert t.field_problems(boxes, [*fields, extra]) == [
        "“Costs awarded” (Costs) is not a box in the template: fields cannot be added."
    ]


def test_incomplete_fields_say_what_is_missing():
    boxes, fields = _proposed()
    changed = [
        f.model_copy(update={"type": "dropdown", "options": []})
        if f.tag == "Reference"
        else f.model_copy(update={"rules": []})
        if f.tag == "Year"
        else f.model_copy(update={"type": "text"})
        if f.tag == "JudgmentText"
        else f
        for f in fields
    ]
    assert t.field_problems(boxes, changed) == [
        "“Reference” needs at least one option, or a content list to choose from.",
        "Write the text BenchNotes prints in “Year”.",
        "Link at least one box to the dictated text.",
    ]
    # DIAAT-416: several boxes can take dictation, each a section named by its label...
    two = [f.model_copy(update={"type": "dictated"}) if f.tag == "Party2Rep" else f for f in fields]
    assert t.field_problems(boxes, two) == []
    # ...which judges choose it by, so no two can share one.
    same = [f.model_copy(update={"label": " judgment TEXT"}) if f.tag == "Party2Rep" else f for f in two]
    assert t.field_problems(boxes, same) == [
        (
            "Each box for the dictated text is a section judges choose by its name, so each needs its own:"
            " “ judgment TEXT”, “Judgment text”."
        )
    ]


def test_after_a_new_file_only_the_boxes_it_still_has_keep_their_fields():
    _, fields = _proposed()
    new_boxes = t.find_boxes(make_template([[Sdt("Reference")], [Sdt("Costs")], [Sdt("JudgmentText")]]))
    kept = t.merge_fields(new_boxes, fields)
    assert [f.tag for f in kept] == ["Reference", "JudgmentText"]
    assert t.field_problems(new_boxes, kept) == ["The box “Costs” (Costs) has no field linked to it."]


# The judge's values and the document ------------------------------------------------


def _fields(**changes):
    _, fields = _proposed()
    return [f.model_copy(update=changes[f.tag]) if f.tag in changes else f for f in fields]


def test_the_judges_values_are_checked_against_the_fields():
    fields = _fields(Party2={"required": False}, Party2Title={"required": False}, Party2Rep={"required": False})
    kept, problems = t.check_values(
        fields,
        {"Reference": " 1234/2026 ", "HearingDate": "2026-02-31", "Party1": "", "Party1Title": "Judge", "Extra": "x"},
        {},
    )
    assert problems == [
        "“Extra” is not a field of this template.",
        "“Hearing date” must be a date.",
        "“Party1Name” is required.",
        "“Party1Title” has a choice that is not one of its options.",
    ]
    assert kept == {"Reference": "1234/2026"}


def _frameworks(titles: dict[str, str], texts: dict[str, str] | None = None) -> dict[str, cl.ContentList]:
    """The jurisdiction's lists: its legal frameworks, in this order, as migration 0021 made
    them a list (the list templates saved before content lists name)."""
    frameworks = {
        "id": cl.LEGAL_FRAMEWORKS,
        "name": "Legal frameworks",
        "parts": [
            {"id": "content", "name": "Content", "tag": "LegalFramework", "kind": "long_text"},
            {"id": "issues", "name": "Issues", "tag": "Issues", "kind": "lines"},
        ],
        "items": [
            {"id": i, "title": title, "values": {"content": (texts or {}).get(i, ""), "issues": []}}
            for i, title in titles.items()
        ],
    }
    return cl.by_id(cl.content_lists({"lists": [frameworks]}))


def _filled(fields, values, lists=None, **context):
    lists = lists or {}
    kept, problems = t.check_values(fields, values, lists)
    assert problems == []
    texts = t.box_text(
        fields,
        kept,
        t.FillContext(
            jurisdiction_name="Employment Tribunals (ET)",
            year=2026,
            dictated_texts=t.dictated_texts(
                fields, None, ["The claim succeeds."], "<p>Costs are <strong>reserved</strong>.</p>"
            ),
            lists=lists,
            **context,
        ),
    )
    return texts


def test_the_document_has_the_values_and_unused_optional_lines_are_removed(tmp_path):
    fields = _fields(Party2={"required": False}, Party2Title={"required": False}, Party2Rep={"required": False})
    values = {"Reference": "1234/2026", "HearingDate": "2026-02-12", "Party1": "A Smith", "Party1Title": "Claimant"}
    data = make_template(JUDGMENT, header=["Case Number: ", Sdt("Reference")])
    output = t.fill_template(data, _filled(fields, values), tmp_path / "out.docx")

    document = output.read_bytes()
    assert document_text(document) == [
        "Jurisdiction: Employment Tribunals (ET)",
        "Case Number: 1234/2026",
        "Heard on 12 February 2026",
        "A Smith (Claimant)",
        "The claim succeeds.\n\nCosts are reserved.",
        "© Crown copyright 2026",
    ]
    assert document_text(document, header_part(document)) == ["Case Number: 1234/2026"]


def test_a_paragraph_keeps_its_text_when_only_some_of_its_boxes_are_empty(tmp_path):
    fields = _fields(Party2Title={"required": False}, Party2Rep={"required": False})
    values = {
        "Reference": "1",
        "HearingDate": "2026-02-12",
        "Party1": "A",
        "Party1Title": "Claimant",
        "Party2": "B",
        "Party2Rep": "Ms Counsel",
    }
    output = t.fill_template(make_template(JUDGMENT), _filled(fields, values), tmp_path / "out.docx")
    text = document_text(output.read_bytes())
    assert "B ()" in text
    assert "For the : Ms Counsel" in text


def test_every_field_type_is_written_as_text(tmp_path):
    paragraphs = [[Sdt(tag)] for tag in ("Count", "Agreed", "Reliefs", "Issues", "JudgmentText")]
    data = make_template(paragraphs)
    boxes = t.find_boxes(data)
    fields = [
        t.TemplateField(tag="Count", label="Count", type="number"),
        t.TemplateField(tag="Agreed", label="Agreed", type="yes_no"),
        t.TemplateField(tag="Reliefs", label="Reliefs", type="multi_select", options=["Costs", "Damages", "Interest"]),
        t.TemplateField(tag="Issues", label="Issues", type="multi_select", content_list=cl.LEGAL_FRAMEWORKS),
        t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated"),
    ]
    assert t.field_problems(boxes, fields) == []
    values = {"Count": "3", "Agreed": False, "Reliefs": ["Interest", "Costs"], "Issues": ["unfair", "wages"]}
    titles = {"wages": "Unlawful deductions", "unfair": "Unfair dismissal", "other": "Other"}
    output = t.fill_template(data, _filled(fields, values, _frameworks(titles)), tmp_path / "out.docx")
    assert document_text(output.read_bytes())[:4] == [
        "3",
        "No",
        "Costs, Interest",  # in the options' order, whatever order they were chosen in
        "Unlawful deductions, Unfair dismissal",  # in the list's order
    ]


def test_choices_must_be_the_fields_options():
    fields = [
        t.TemplateField(tag="Reliefs", label="Reliefs", type="multi_select", options=["Costs"]),
        t.TemplateField(tag="Issues", label="Issues", type="multi_select", content_list=cl.LEGAL_FRAMEWORKS),
        t.TemplateField(tag="Agreed", label="Agreed", type="yes_no"),
        t.TemplateField(tag="Count", label="Count", type="number"),
    ]
    _, problems = t.check_values(
        fields, {"Reliefs": ["Fees"], "Issues": ["x"], "Agreed": "yes", "Count": "three"}, _frameworks({"y": "Y"})
    )
    assert problems == [
        "“Reliefs” has a choice that is not one of its options.",
        "“Issues” has a choice that is not one of its options.",
        "“Agreed” must be yes or no.",
        "“Count” must be a number.",
    ]


def test_the_dictated_text_is_the_transcript_then_the_judges_own_text():
    html = "<h2>Reasons</h2><p>First.<br>Same paragraph.</p><ul><li>One</li><li>Two</li></ul><p></p>"
    assert t.dictated_text([" Spoken. ", ""], html) == "Spoken.\n\nReasons\n\nFirst.\nSame paragraph.\n\n• One\n\n• Two"


def test_a_damaged_part_of_the_file_is_reported_as_damaged():
    """A zip entry whose data does not match its checksum."""
    import io
    import zipfile

    stored = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(make_template(JUDGMENT))) as source, zipfile.ZipFile(stored, "w") as target:
        for item in source.infolist():
            target.writestr(item.filename, source.read(item.filename), compress_type=zipfile.ZIP_STORED)
    data = bytearray(stored.getvalue())
    at = data.index(b"<Relationships")  # the first .rels part, stored as it is
    data[at + 1] ^= 0x20
    with pytest.raises(t.TemplateFileError, match="damaged"):
        t.check_template_file(bytes(data))


def test_a_table_cell_whose_only_box_is_empty_keeps_an_empty_paragraph(tmp_path):
    """Word needs a paragraph in every cell: the cell is emptied, not removed."""
    import io

    from docx import Document
    from docx.oxml import parse_xml

    from tests.unit.template_docx import _sdt_xml

    document = Document()
    document.add_paragraph().add_run("Judgment: ")
    document.paragraphs[-1]._p.append(parse_xml(_sdt_xml(Sdt("JudgmentText"))))
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.paragraphs[0].add_run("For the claimant: ")
    cell.paragraphs[0]._p.append(parse_xml(_sdt_xml(Sdt("Rep"))))
    out = io.BytesIO()
    document.save(out)
    data = out.getvalue()
    fields = [
        t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated"),
        t.TemplateField(tag="Rep", label="Representative", required=False),
    ]
    assert t.field_problems(t.find_boxes(data), fields) == []

    output = t.fill_template(data, {"JudgmentText": "Granted."}, tmp_path / "out.docx")

    filled = Document(str(output))
    (cell_paragraph,) = filled.tables[0].cell(0, 0).paragraphs
    assert cell_paragraph.text == ""  # neither the label nor the box is left
    assert document_text(output.read_bytes()) == ["Judgment: Granted."]


# The legal framework text (DIAAT-415) ------------------------------------------------

FRAMEWORK_TEXTS = {
    "protection": "**Protection claims**\n\nThe appellant must show:\n\n1. a real risk\n2. no protection at home",
    "demo_rule": "The Demo Rule applies.\n\n- first point\n- second point",
    "unused": "Never chosen.",
}
FRAMEWORK_TITLES = {"protection": "Protection", "demo_rule": "Demo Rule", "unused": "Unused"}


def _framework_template(**framework):
    data = make_template(
        [["Issues: ", Sdt("Issues")], [Sdt("LegalFramework", "Legal framework")], [Sdt("JudgmentText")]]
    )
    fields = [
        t.TemplateField(tag="Issues", label="Issues", type="legal_issues", required=False),
        t.TemplateField(
            tag="LegalFramework", label="Legal framework", type="benchnotes", source="legal_framework"
        ).model_copy(update=framework),
        t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated"),
    ]
    return data, fields


def _framework_filled(tmp_path, fields, values, data):
    texts = _filled(fields, values, _frameworks(FRAMEWORK_TITLES, FRAMEWORK_TEXTS))
    return t.fill_template(data, texts, tmp_path / "out.docx").read_bytes()


def _paragraphs(document: bytes) -> list[tuple[str, bool]]:
    """Each non-empty paragraph's text, and whether its runs are bold."""
    from lxml import etree

    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    root = etree.fromstring(zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml"))
    found = []
    for p in root.iter(f"{{{w}}}p"):
        text = "".join(p.xpath(".//w:t/text()", namespaces={"w": w}))
        if text.strip():
            found.append((text, bool(p.xpath(".//w:r/w:rPr/w:b", namespaces={"w": w}))))
    return found


def test_boxes_named_for_a_list_and_its_part_ask_for_its_items_and_print_the_part():
    boxes = t.find_boxes(make_template([[Sdt("LegalIssues")], [Sdt("LegalFramework")]]))
    lists = list(_frameworks(FRAMEWORK_TITLES).values())
    issues, framework = t.link_lists([t.propose_field(b, lists) for b in boxes])
    assert (issues.type, issues.content_list, issues.required) == ("multi_select", cl.LEGAL_FRAMEWORKS, True)
    assert (framework.type, framework.question, framework.part, framework.required) == (
        "from_list",
        "LegalIssues",
        "content",
        False,
    )
    # Without lists to match, a box is asked for as text.
    assert [t.propose_field(b).type for b in boxes] == ["text", "text"]


@pytest.mark.parametrize("tag", ["LegalFrameworkContent", "Legal_Framework_Text"])
def test_the_legal_frameworks_text_is_found_by_its_older_tags_too(tag):
    boxes = t.find_boxes(make_template([[Sdt("LegalIssues")], [Sdt(tag)]]))
    lists = list(_frameworks(FRAMEWORK_TITLES).values())
    _, framework = t.link_lists([t.propose_field(b, lists) for b in boxes])
    assert (framework.type, framework.question, framework.part) == ("from_list", "LegalIssues", "content")


def test_a_word_dropdown_named_for_a_list_asks_for_its_items():
    hearings = cl.ContentList(
        id="hearings", name="Hearing types", parts=(cl.Part("text", "Hearing text", "HearingText", "long_text"),), items=()
    )
    boxes = t.find_boxes(
        make_template(
            [
                [Sdt("HearingType", kind="dropdown", options=["Video", "In person"])],
                [Sdt("HearingText")],
                [Sdt("Outcome", kind="dropdown", options=["Allowed", "Dismissed"])],
            ]
        )
    )
    question, printed, outcome = t.link_lists([t.propose_field(b, [hearings]) for b in boxes])
    # One question, on the list: the box printing its wording prints what was chosen there.
    assert (question.type, question.content_list, question.options) == ("dropdown", "hearings", [])
    assert (printed.type, printed.question, printed.part) == ("from_list", "HearingType", "text")
    # A dropdown named for no list keeps the options typed into it.
    assert (outcome.type, outcome.content_list, outcome.options) == ("dropdown", None, ["Allowed", "Dismissed"])


def test_a_box_named_only_for_a_part_asks_for_the_items_itself():
    """As the IAC's HearingTitle box asks for the hearing type and prints its title."""
    (box,) = t.find_boxes(make_template([[Sdt("LegalFramework")]]))
    (field,) = t.link_lists([t.propose_field(box, list(_frameworks(FRAMEWORK_TITLES).values()))])
    assert (field.type, field.content_list, field.part, field.question) == (
        "multi_select",
        cl.LEGAL_FRAMEWORKS,
        "content",
        None,
    )


def test_fields_saved_before_content_lists_read_as_the_types_that_replace_them():
    _, fields = _framework_template()
    fields = [*fields, t.TemplateField(tag="Year", label="Year", type="benchnotes", source="year")]
    issues, framework, _, year = t.modernise(fields)
    assert (issues.type, issues.content_list) == ("multi_select", cl.LEGAL_FRAMEWORKS)
    assert (framework.type, framework.question, framework.part, framework.source, framework.every_question) == (
        "from_list",
        "Issues",
        "content",
        None,
        True,
    )
    assert (year.type, [r.text for r in year.rules]) == ("written", ["{{Year}}"])


def test_an_old_legal_framework_box_prints_the_frameworks_chosen_in_every_legal_issues_question():
    """As it did before content lists, in the jurisdiction's order and each once."""
    _, fields = _framework_template()
    fields = [*fields, t.TemplateField(tag="MoreIssues", label="More issues", type="legal_issues", required=False)]
    lists = _frameworks(FRAMEWORK_TITLES, FRAMEWORK_TEXTS)
    texts = _filled(fields, {"Issues": ["demo_rule"], "MoreIssues": ["protection", "demo_rule"]}, lists)
    assert [p.text for p in texts["LegalFramework"]][:2] == ["Protection claims", "The appellant must show:"]
    assert sum(p.text == "The Demo Rule applies." for p in texts["LegalFramework"]) == 1
    # A box set up since prints its own question's only.
    own = [f.model_copy(update={"every_question": False}) for f in t.modernise(fields)]
    texts = _filled(own, {"Issues": ["demo_rule"], "MoreIssues": ["protection"]}, lists)
    assert next(p.text for p in texts["LegalFramework"]) == "The Demo Rule applies."
    assert not any(p.text == "Protection claims" for p in texts["LegalFramework"])


def test_every_question_is_kept_only_for_a_box_printing_from_a_list_and_stored_only_when_set():
    _, fields = _framework_template()
    framework = t.normalise_fields(fields)[1]
    assert framework.stored()["every_question"] is True
    as_text = t.normalise_fields([framework.model_copy(update={"type": "written"})])[0]
    assert not as_text.every_question
    assert "every_question" not in as_text.stored()


def test_an_old_year_box_still_prints_the_year_beside_a_question_tagged_year():
    fields = t.modernise(
        [
            t.TemplateField(tag="Year", label="Year of the claim"),
            t.TemplateField(tag="Published", label="Published", type="benchnotes", source="year"),
        ]
    )
    assert [r.text for r in fields[1].rules] == ["{{BenchNotes.Year}}"]
    assert t._rule_problems(fields[1], fields) == []
    texts = _filled(fields, {"Year": "2019"})
    assert (texts["Year"], texts["Published"]) == ("2019", "2026")


def test_the_legal_framework_text_needs_a_question_to_print_the_answers_of():
    data, fields = _framework_template()
    boxes = t.find_boxes(data)
    assert t.field_problems(boxes, fields) == []
    # Printing the items' titles is no part: it saves (the editor's "Their titles").
    titles = [f.model_copy(update={"part": None}) if f.type == "from_list" else f for f in t.modernise(fields)]
    assert t.field_problems(boxes, titles) == []
    without = [f.model_copy(update={"type": "text"}) if f.tag == "Issues" else f for f in fields]
    assert t.field_problems(boxes, without) == [
        "Choose the question whose answers “Legal framework” prints: one that chooses from a list."
    ]


def test_the_chosen_frameworks_text_goes_in_its_box_in_order_with_its_formatting(tmp_path):
    data, fields = _framework_template()
    # Chosen in the other order: the text follows the Legal Text Manager's order.
    document = _framework_filled(tmp_path, fields, {"Issues": ["demo_rule", "protection"]}, data)
    assert _paragraphs(document)[:8] == [
        ("Issues: Protection, Demo Rule", False),
        ("Protection claims", True),
        ("The appellant must show:", False),
        ("(a) a real risk", False),
        ("(b) no protection at home", False),
        ("The Demo Rule applies.", False),
        ("• first point", False),
        ("• second point", False),
    ]


def test_one_framework_chosen_gives_only_its_text(tmp_path):
    data, fields = _framework_template()
    document = _framework_filled(tmp_path, fields, {"Issues": ["demo_rule"]}, data)
    assert document_text(document)[:4] == [
        "Issues: Demo Rule",
        "The Demo Rule applies.",
        "• first point",
        "• second point",
    ]


def test_a_framework_chosen_in_two_questions_is_printed_once(tmp_path):
    data = make_template([[Sdt("Issues")], [Sdt("MoreIssues")], [Sdt("LegalFramework")], [Sdt("JudgmentText")]])
    fields = [
        t.TemplateField(tag="Issues", label="Issues", type="legal_issues"),
        t.TemplateField(tag="MoreIssues", label="More issues", type="legal_issues"),
        t.TemplateField(tag="LegalFramework", label="Legal framework", type="benchnotes", source="legal_framework"),
        t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated"),
    ]
    values = {"Issues": ["demo_rule"], "MoreIssues": ["demo_rule"]}
    document = _framework_filled(tmp_path, fields, values, data)
    assert document_text(document).count("The Demo Rule applies.") == 1


def test_with_no_framework_chosen_the_box_and_its_line_are_removed(tmp_path):
    data, fields = _framework_template()
    document = _framework_filled(tmp_path, fields, {}, data)
    assert document_text(document) == ["The claim succeeds.\n\nCosts are reserved."]


def test_with_no_framework_chosen_the_when_left_empty_text_is_printed(tmp_path):
    data, fields = _framework_template(empty_text="No legal framework applies.")
    document = _framework_filled(tmp_path, fields, {}, data)
    assert document_text(document)[0] == "No legal framework applies."


def test_when_left_empty_text_is_kept_only_for_a_legal_framework_box_and_stored_only_when_set():
    _, fields = _framework_template(empty_text="  ")
    fields = [*fields, t.TemplateField(tag="Reference", label="Reference", empty_text="n/a")]
    normalised = {f.tag: f for f in t.normalise_fields(fields)}
    assert normalised["LegalFramework"].empty_text is None
    assert normalised["Reference"].empty_text is None
    assert "empty_text" not in normalised["LegalFramework"].stored()
    set_text = t.normalise_fields(_framework_template(empty_text="None.")[1])[1]
    assert set_text.stored()["empty_text"] == "None."


def test_a_prefill_is_kept_only_for_a_text_field_and_stored_only_when_set():
    fields = [
        t.TemplateField(tag="Judge", label="Judge", prefill="judge_name"),
        t.TemplateField(tag="HearingDate", label="Hearing date", type="date", prefill="judge_name"),
    ]
    judge, day = t.normalise_fields(fields)
    assert judge.stored()["prefill"] == "judge_name"
    assert day.prefill is None
    assert "prefill" not in day.stored()


def test_a_title_can_be_hidden_only_for_a_question_and_is_stored_only_when_hidden():
    fields = [
        t.TemplateField(tag="Party1", label="Party 1", hide_label=True),
        t.TemplateField(tag="Year", label="Year", type="benchnotes", source="year", hide_label=True),
        t.TemplateField(tag="Reference", label="Reference"),
    ]
    party, year, reference = t.normalise_fields(fields)
    assert party.stored()["hide_label"] is True
    assert year.hide_label is False  # BenchNotes fills it: the judge never sees it
    assert "hide_label" not in year.stored()
    assert "hide_label" not in reference.stored()


# Text depending on an answer (DIAAT-411) --------------------------------------------

APPELLANT_ABSENT = (
    "The appellant failed to attend the hearing. I considered **rule 28**.\n\n"
    "It was in the interests of justice to proceed because [REASONS]."
)
RESPONDENT_ABSENT = "The respondent was not represented at the hearing."


def _answer_template(*rules: dict, **extra):
    data = make_template(
        [
            ["Case Number: ", Sdt("Reference")],
            [Sdt("Rule28", "Rule 28")],
            [Sdt("JudgmentText")],
        ]
    )
    fields = [
        t.TemplateField(tag="Reference", label="Case number", required=False),
        t.TemplateField(tag="Attendance", label="Appellant", type="dropdown", options=["Attended", "Did not attend"]),
        t.TemplateField(tag="Represented", label="Respondent represented", type="yes_no"),
        t.TemplateField(tag="Panel", label="Panel", type="multi_select", options=["Lay member", "Doctor"], required=False),
        t.TemplateField(
            tag="Rule28", label="Rule 28", type="benchnotes", source="answer_text", rules=list(rules)
        ).model_copy(update=extra),
        t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated"),
    ]
    return data, fields


RULE_28 = (
    {"field": "Attendance", "answer": "Did not attend", "text": APPELLANT_ABSENT},
    {"field": "Represented", "answer": "no", "text": RESPONDENT_ABSENT},
)


def _answer_filled(tmp_path, fields, values, data) -> bytes:
    return t.fill_template(data, _filled(fields, values), tmp_path / "out.docx").read_bytes()


def test_each_rule_whose_answer_was_given_prints_its_text_in_order(tmp_path):
    data, fields = _answer_template(*RULE_28)
    document = _answer_filled(tmp_path, fields, {"Attendance": "Did not attend", "Represented": False}, data)
    assert document_text(document) == [
        "The appellant failed to attend the hearing. I considered rule 28.",
        "It was in the interests of justice to proceed because [REASONS].",
        "The respondent was not represented at the hearing.",
        "The claim succeeds.\n\nCosts are reserved.",
    ]
    # Formatted as the admin wrote it.
    assert ("rule 28", True, False) in _runs(document, "The appellant failed to attend the hearing. I considered rule 28.")


def test_with_no_rule_applying_the_box_and_its_line_are_removed(tmp_path):
    data, fields = _answer_template(*RULE_28)
    document = _answer_filled(tmp_path, fields, {"Attendance": "Attended", "Represented": True}, data)
    assert document_text(document) == ["The claim succeeds.\n\nCosts are reserved."]


def test_a_rule_can_depend_on_one_choice_of_a_list(tmp_path):
    data, fields = _answer_template({"field": "Panel", "answer": "Doctor", "text": "A doctor sat with me."})
    values = {"Attendance": "Attended", "Represented": True}
    with_doctor = _answer_filled(tmp_path, fields, {**values, "Panel": ["Lay member", "Doctor"]}, data)
    assert document_text(with_doctor)[0] == "A doctor sat with me."
    without = _answer_filled(tmp_path, fields, {**values, "Panel": ["Lay member"]}, data)
    assert document_text(without) == ["The claim succeeds.\n\nCosts are reserved."]


def test_rules_that_cannot_work_are_named():
    _, fields = _answer_template()
    assert t.field_problems(t.find_boxes(_answer_template()[0]), fields)[-1:] == [
        "Write the text BenchNotes prints in “Rule 28”."
    ]
    _, fields = _answer_template(
        {"field": "Reference", "answer": "1", "text": "Text."},
        {"field": "Attendance", "answer": "Absent", "text": "Text."},
        {"field": "Represented", "answer": "maybe", "text": "Text."},
        {"field": "Represented", "answer": "yes", "text": "  "},
        {"field": "", "answer": "", "text": "Text."},  # printed always
        {"field": "Attendance", "answer": "", "text": "Text."},
    )
    problems = t.field_problems([], fields)
    assert [p for p in problems if "of “Rule 28”" in p] == [
        "Paragraph 1 of “Rule 28” depends on a question that is not a choose or yes/no question.",
        "Paragraph 2 of “Rule 28” depends on an answer “Appellant” no longer has: choose another.",
        "Paragraph 3 of “Rule 28” depends on an answer “Respondent represented” no longer has: choose another.",
        "Paragraph 4 of “Rule 28” has no text to print.",
        "Choose the answer of “Appellant” paragraph 6 of “Rule 28” depends on.",
    ]


def test_rules_are_kept_only_for_their_box_and_stored_only_when_set():
    _, fields = _answer_template(*RULE_28)
    fields = [*fields, t.TemplateField(tag="Other", label="Other", rules=[t.AnswerRule(**RULE_28[0])])]
    normalised = {f.tag: f for f in t.normalise_fields(fields)}
    assert [r["answer"] for r in normalised["Rule28"].stored()["rules"]] == ["Did not attend", "no"]
    assert normalised["Other"].rules is None
    assert "rules" not in normalised["Other"].stored()
    assert "rules" not in normalised["Reference"].stored()


# Answers in a rule's text (DIAAT-412) ----------------------------------------------


@pytest.mark.parametrize(
    ("text", "answers", "printed"),
    [
        # The IAC's representative sentences.
        ("{{Name}}, Home Office Presenting Officer", {"Name": "J Bloggs"}, ["J Bloggs, Home Office Presenting Officer"]),
        ("{{Name}}, Counsel", {"Name": ""}, ["Counsel"]),
        ("Counsel, {{Name}}", {"Name": ""}, ["Counsel"]),
        ("X, {{Name}}, Y", {"Name": ""}, ["X, Y"]),
        ("{{First}}, {{Second}}, Counsel", {"First": "", "Second": "B"}, ["B, Counsel"]),
        # Empty: no gap, stray space, comma, formatting or brackets left behind.
        ("Heard by {{Name}} today.", {"Name": ""}, ["Heard by today."]),
        ("Heard by {{Name}}.", {"Name": ""}, ["Heard by."]),
        ("{{Name}} attended.", {"Name": ""}, ["attended."]),
        ("**{{Name}}**, Counsel", {"Name": ""}, ["Counsel"]),
        ("Counsel (*{{Name}}*) attended", {"Name": ""}, ["Counsel attended"]),
        ("Counsel ({{Name}}, of chambers)", {"Name": ""}, ["Counsel (of chambers)"]),
        ("Counsel [{{Name}}] attended", {"Name": ""}, ["Counsel attended"]),
        ("Counsel **({{Name}})** attended", {"Name": ""}, ["Counsel attended"]),
        ("Counsel <u>{{Name}}</u>, attended", {"Name": ""}, ["Counsel attended"]),
        ("Counsel ({{First}} {{Last}}) attended", {"First": "", "Last": ""}, ["Counsel attended"]),
        ("**{{Name}},** Counsel", {"Name": ""}, ["Counsel"]),
        ("Ref `{{Ref}}`, Counsel", {"Ref": ""}, ["Ref Counsel"]),
        ("Counsel ( {{Name}} ) attended", {"Name": ""}, ["Counsel attended"]),
        ("Counsel [ {{Name}} ] attended", {"Name": ""}, ["Counsel attended"]),
        ("Counsel <u> {{Name}} </u>, attended", {"Name": ""}, ["Counsel attended"]),
        # A space beside formatting is kept between words.
        ("**Counsel** {{Name}} attended", {"Name": ""}, ["Counsel attended"]),
        ("Counsel {{Name}} **attended**", {"Name": ""}, ["Counsel attended"]),
        ("<u>Counsel</u> {{Name}} attended", {"Name": ""}, ["Counsel attended"]),
        # A list item keeps what else it holds.
        ("- {{Name}}\n  represented the respondent", {"Name": ""}, ["• represented the respondent"]),
        ("- {{Name}}\n\n  More text\n- Other", {"Name": ""}, ["• More text", "• Other"]),
        ("X, {{First}}, {{Last}}, Y", {"First": "", "Last": ""}, ["X, Y"]),
        ("X, {{First}} {{Last}}, Y", {"First": "", "Last": ""}, ["X, Y"]),
        ("- {{A}}\n\n  {{B}}\n\n  More text", {"A": "", "B": ""}, ["• More text"]),
        # Only what wraps nothing but empty answers goes.
        ("**Counsel {{Name}}**", {"Name": ""}, ["Counsel"]),
        ("Counsel ({{First}} {{Last}})", {"First": "", "Last": "Bloggs"}, ["Counsel (Bloggs)"]),
        # A list item left with nothing goes; the admin's own lines stay.
        ("Present:\n\n- {{A}}\n- {{B}}", {"A": "", "B": "X"}, ["Present:", "• X"]),
        # As typed, whatever it holds: nothing in an answer formats the document.
        ("**For:** {{Name}}", {"Name": "*J* [x](y) # 1. a_b\n\nc"}, ["For: *J* [x](y) # 1. a_b c"]),
        ("{{Name}}", {"Name": "<u>x</u> \\*y\\*"}, ["<u>x</u> \\*y\\*"]),
        ("Ref `{{Ref}}` and ``{{Ref}}`` and \\`{{Ref}}", {"Ref": "x` **b** `y"}, ["Ref x` **b** `y and x` **b** `y and `x` **b** `y"]),
        ("```\n{{Ref}}\n```", {"Ref": "A-1"}, ["A-1"]),
        # Single braces, which text saved before placeholders may hold, are never read as one;
        # nor is a placeholder naming no question.
        ("Keep {Name} and {{Other}}", {"Name": "x"}, ["Keep {Name} and {{Other}}"]),
    ],
)
def test_answers_are_filled_in_as_typed_with_no_gap_where_one_is_empty(text, answers, printed):
    assert [p.shown_text for p in t.answer_paragraphs(text, answers)] == printed


def test_an_empty_answer_leaves_the_formatting_around_it_as_it_was():
    (bold_before,) = t.answer_paragraphs("**Counsel** {{Name}} attended", {"Name": ""})
    assert [(r.text, r.bold) for r in bold_before.runs] == [("Counsel", True), (" attended", False)]
    (empty_underlined,) = t.answer_paragraphs("Counsel <u> {{Name}} </u>, attended", {"Name": ""})
    assert not empty_underlined.underline
    (underlined,) = t.answer_paragraphs("<u>Counsel</u> {{Name}} attended", {"Name": ""})
    assert underlined.underline
    (nested,) = t.answer_paragraphs("Counsel <u>**{{Name}}**</u>, attended", {"Name": ""})
    assert (nested.text, nested.underline) == ("Counsel attended", False)
    (kept,) = t.answer_paragraphs("Counsel <u>**{{Name}}** QC</u>, attended", {"Name": ""})
    assert (kept.text, kept.underline) == ("Counsel QC, attended", True)


def test_long_answers_are_filled_in_whole():
    text = " ".join(["{{Name}}"] * 1000)
    (paragraph,) = t.answer_paragraphs(text, {"Name": "x" * 5000})
    assert paragraph.text == " ".join(["x" * 5000] * 1000)
    assert len(paragraph.runs) == 1


def test_an_answer_takes_the_formatting_of_where_it_is():
    (paragraph,) = t.answer_paragraphs("For **{{Name}}**, Counsel", {"Name": "*J*"})
    assert [(r.text, r.bold) for r in paragraph.runs] == [("For ", False), ("*J*", True), (", Counsel", False)]
    assert not paragraph.underline


def test_a_rule_prints_the_answers_as_their_boxes_would(tmp_path):
    data, fields = _answer_template(
        {"field": "Represented", "answer": "yes", "text": "{{Reference}}, for the respondent, on {{Heard}}: {{Panel}}."},
        {"field": "Represented", "answer": "no", "text": "{{Reference}}, Counsel"},
    )
    fields.insert(1, t.TemplateField(tag="Heard", label="Heard", type="date", required=False))
    values = {"Attendance": "Attended", "Reference": "J *Bloggs*", "Heard": "2026-02-12", "Panel": ["Doctor"]}
    present = _answer_filled(tmp_path, fields, {**values, "Represented": True}, data)
    assert document_text(present)[1] == "J *Bloggs*, for the respondent, on 12 February 2026: Doctor."
    # Underlining typed by the judge is printed, not applied.
    underlined = _answer_filled(tmp_path, fields, {**values, "Reference": "<u>J</u>", "Represented": True}, data)
    assert document_text(underlined)[1].startswith("<u>J</u>, for the respondent")
    assert _runs(present, "J *Bloggs*, for the respondent, on 12 February 2026: Doctor.")[0][1:] == (False, False)
    unnamed = _answer_filled(tmp_path, fields, {"Attendance": "Attended", "Represented": False}, data)
    assert document_text(unnamed)[0] == "Counsel"


def test_a_rule_printing_an_answer_that_is_not_a_question_is_named():
    _, fields = _answer_template(
        {"field": "Represented", "answer": "no", "text": "{{Rule28}} {{JudgmentText}} {{Nobody}} {{Nobody}} {{Reference}} {sic}"},
    )
    assert [p for p in t.field_problems([], fields) if "prints the answer" in p] == [
        f"Paragraph 1 of “Rule 28” prints the answer to “{tag}”, which is not a question the judge answers."
        for tag in ("Rule28", "JudgmentText", "Nobody")
    ]


def _runs(document: bytes, text: str) -> list[tuple[str, bool, bool]]:
    """The runs of the paragraph reading ``text``: their text, bold and italic."""
    from lxml import etree

    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    root = etree.fromstring(zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml"))
    for p in root.iter(f"{{{w}}}p"):
        if "".join(p.xpath(".//w:t/text()", namespaces={"w": w})) == text:
            return [
                (
                    "".join(r.xpath("./w:t/text()", namespaces={"w": w})),
                    bool(r.xpath("./w:rPr/w:b", namespaces={"w": w})),
                    bool(r.xpath("./w:rPr/w:i", namespaces={"w": w})),
                )
                for r in p.xpath(".//w:r[w:t]", namespaces={"w": w})
            ]
    raise AssertionError(f"no paragraph reads {text!r}")


def test_bold_and_italic_within_a_line_stay_on_their_words(tmp_path):
    data, fields = _framework_template()
    texts = _filled(
        fields,
        {"Issues": ["protection"]},
        _frameworks(
            FRAMEWORK_TITLES,
            {"protection": "Section 82 of the **2002 Act**, as in *Smith v Jones*.\n\n1. a **real** risk"},
        ),
    )
    document = t.fill_template(data, texts, tmp_path / "out.docx").read_bytes()
    assert _runs(document, "Section 82 of the 2002 Act, as in Smith v Jones.") == [
        ("Section 82 of the ", False, False),
        ("2002 Act", True, False),
        (", as in ", False, False),
        ("Smith v Jones", False, True),
        (".", False, False),
    ]
    assert _runs(document, "(a) a real risk") == [
        ("(a) ", False, False),
        ("a ", False, False),
        ("real", True, False),
        (" risk", False, False),
    ]


def _box_lines(markdown: str) -> list[tuple[str | None, float | None]]:
    from transcribe_api.documents.lib.markdown_to_blocks import markdown_to_blocks

    return [(p.label, p.left_indent_pt) for p in t.box_paragraphs(markdown_to_blocks(markdown))]


def test_list_labels_go_on_past_z_and_x_rather_than_starting_again():
    labels = [label for label, _ in _box_lines("\n".join(f"{i}. item" for i in range(1, 29)))]
    assert labels[25:] == ["(z)", "(aa)", "(ab)"]
    nested = _box_lines("1. top\n" + "\n".join(f"   {i}. item" for i in range(1, 12)))
    assert [label for label, _ in nested[-2:]] == ["(x)", "(xi)"]


def test_a_nested_bulleted_list_stays_bulleted_and_indented_further():
    assert _box_lines("- First\n  - Nested\n- Second") == [("•", 36.0), ("•", 72.0), ("•", 36.0)]
    assert _box_lines("1. one\n   - point\n2. two") == [("(a)", 36.0), ("•", 72.0), ("(b)", 36.0)]


def test_in_a_quote_bold_stays_on_its_words_and_the_quote_is_italic_throughout():
    from transcribe_api.documents.lib.markdown_to_blocks import markdown_to_blocks

    item, heading = t.box_paragraphs(markdown_to_blocks("> 1. a **real** risk\n\n> **Scope**"))
    assert [(r.text, r.bold, r.italic) for r in item.runs] == [
        ("(a)\t", False, True),
        ("a ", False, True),
        ("real", True, True),
        (" risk", False, True),
    ]
    assert [(r.text, r.bold, r.italic) for r in heading.runs] == [("Scope", True, True)]


def _framework_box_xml(data: bytes, change) -> bytes:
    """``data`` with the paragraph holding the LegalFramework box changed by ``change(p)``."""
    from lxml import etree

    def transform(content: bytes) -> bytes:
        root = etree.fromstring(content)
        w = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        (paragraph,) = root.xpath("//w:p[w:sdt/w:sdtPr/w:tag[@w:val='LegalFramework']]", namespaces=w)
        change(paragraph, w)
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    return replace_part(data, "word/document.xml", transform)


def test_bold_is_written_even_where_the_template_turns_it_off(tmp_path):
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls
    from lxml import etree

    def plain(paragraph, w):
        (run,) = paragraph.xpath("w:sdt/w:sdtContent/w:r", namespaces=w)
        run.insert(0, parse_xml(f'<w:rPr {nsdecls("w")}><w:b w:val="0"/><w:u w:val="none"/></w:rPr>'))

    data, fields = _framework_template()
    document = _framework_filled(tmp_path, fields, {"Issues": ["protection"]}, _framework_box_xml(data, plain))
    root = etree.fromstring(zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml"))
    w = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}

    def formatting(text):
        (run,) = root.xpath(f"//w:r[w:t='{text}']", namespaces=w)
        return [
            (e.tag.split("}")[1], e.get(f"{{{w['w']}}}val")) for e in run.xpath("w:rPr/w:b | w:rPr/w:u", namespaces=w)
        ]

    assert formatting("Protection claims") == [("b", None), ("u", "none")]
    assert formatting("The appellant must show:") == [("b", "0"), ("u", "none")]


def test_a_bookmark_around_the_framework_box_is_kept(tmp_path):
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    def bookmarked(paragraph, w):
        (sdt,) = paragraph.xpath("w:sdt", namespaces=w)
        sdt.addprevious(parse_xml(f'<w:bookmarkStart {nsdecls("w")} w:id="7" w:name="Framework"/>'))
        sdt.addnext(parse_xml(f'<w:bookmarkEnd {nsdecls("w")} w:id="7"/>'))

    data, fields = _framework_template()
    document = _framework_filled(tmp_path, fields, {"Issues": ["demo_rule"]}, _framework_box_xml(data, bookmarked))
    xml = zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml").decode()
    start, box, end = xml.index('w:name="Framework"'), xml.index("The Demo Rule applies."), xml.index("w:bookmarkEnd")
    assert start < box < end
    assert document_text(document)[1:4] == ["The Demo Rule applies.", "• first point", "• second point"]


def test_underline_and_italic_are_written_even_where_the_template_turns_them_off():
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls, qn

    from transcribe_api.documents.word_document import WordDocument

    template = parse_xml(f'<w:rPr {nsdecls("w")}><w:i w:val="false"/><w:u w:val="none"/></w:rPr>')
    rpr = WordDocument._formatted_rpr(template, bold=False, italic=True, underline=True)
    assert rpr.find(qn("w:i")).get(qn("w:val")) is None
    assert rpr.find(qn("w:u")).get(qn("w:val")) == "single"
    assert rpr.find(qn("w:b")) is None


def test_a_list_items_second_paragraph_is_not_a_new_item():
    assert _box_lines("1. first\n\n   more of it\n2. second") == [("(a)", 36.0), (None, 36.0), ("(b)", 36.0)]


def test_italic_within_a_heading_stays_on_its_words():
    from transcribe_api.documents.lib.markdown_to_blocks import markdown_to_blocks

    (heading,) = t.box_paragraphs(markdown_to_blocks("## Scope of *Smith v Jones*"))
    assert (heading.bold, heading.underline) == (True, True)
    assert [(r.text, r.bold, r.italic) for r in heading.runs] == [
        ("Scope of ", False, False),
        ("Smith v Jones", False, True),
    ]


def test_list_lines_are_not_numbered_again_by_the_boxs_list_style(tmp_path):
    from lxml import etree

    data, fields = _framework_template()
    document = _framework_filled(tmp_path, fields, {"Issues": ["demo_rule"]}, data)
    root = etree.fromstring(zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml"))
    w = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    (item,) = [
        p
        for p in root.xpath("//w:p", namespaces=w)
        if "".join(p.xpath(".//w:t/text()", namespaces=w)) == "• first point"
    ]
    assert item.xpath("w:pPr/w:numPr/w:numId/@w:val", namespaces=w) == ["0"]


def test_a_bookmark_inside_a_box_around_a_paragraph_is_kept(tmp_path):
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    def box_around_paragraph(paragraph, w):
        # <w:p><w:sdt>…<w:r/>…</w:sdt></w:p> → <w:sdt>…<w:p>bookmark <w:r/> bookmark</w:p>…</w:sdt>
        (sdt,) = paragraph.xpath("w:sdt", namespaces=w)
        (content,) = sdt.xpath("w:sdtContent", namespaces=w)
        inner = parse_xml(f"<w:p {nsdecls('w')}/>")
        inner.append(parse_xml(f'<w:bookmarkStart {nsdecls("w")} w:id="7" w:name="Framework"/>'))
        for run in list(content):
            inner.append(run)
        inner.append(parse_xml(f'<w:bookmarkEnd {nsdecls("w")} w:id="7"/>'))
        content.append(inner)
        paragraph.addprevious(sdt)
        paragraph.getparent().remove(paragraph)

    data, fields = _framework_template()
    template = _framework_box_xml(data, box_around_paragraph)
    document = _framework_filled(tmp_path, fields, {"Issues": ["demo_rule"]}, template)
    xml = zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml").decode()
    start, first, last, end = (
        xml.index('w:name="Framework"'),
        xml.index("The Demo Rule applies."),
        xml.index("second point"),
        xml.index("w:bookmarkEnd"),
    )
    assert start < first < last < end


# Dictation sections (DIAAT-416) --------------------------------------------------------

SECTION_FIELDS = [
    t.TemplateField(tag="Reference", label="Case number", type="text"),
    t.TemplateField(tag="Background", label="Background", type="dictated"),
    t.TemplateField(tag="Findings", label="Findings of fact", type="dictated"),
    t.TemplateField(tag="Decision", label="Decision", type="dictated"),
]


def test_the_templates_dictated_boxes_are_its_sections_in_order():
    assert [f.tag for f in t.dictation_sections(SECTION_FIELDS)] == ["Background", "Findings", "Decision"]
    assert t.unknown_sections(SECTION_FIELDS, {"Background": [], "Evidence": []}) == ["Evidence"]


def test_each_section_gets_only_its_own_dictation_and_the_notes_follow_the_last():
    texts = t.dictated_texts(
        SECTION_FIELDS,
        {"Background": ["Heard today."], "Decision": [" The claim succeeds. "]},
        ["(not used: the sections are)"],
        "<p>Costs are reserved.</p>",
    )
    assert texts == {
        "Background": "Heard today.",
        "Findings": "",  # nothing dictated: its box is removed
        "Decision": "The claim succeeds.\n\nCosts are reserved.",
    }


def test_without_sections_all_of_the_dictation_goes_in_the_first_box():
    one_box = [f for f in SECTION_FIELDS if f.tag in ("Reference", "Decision")]
    # One box, as before sections: the dictation and then the notes.
    assert t.dictated_texts(one_box, None, ["Spoken."], "<p>Typed.</p>") == {"Decision": "Spoken.\n\nTyped."}
    # A page from before sections, with a template that has several: all in the first,
    # the notes too, rather than split from the dictation they follow.
    assert t.dictated_texts(SECTION_FIELDS, None, ["Spoken."], "<p>Typed.</p>") == {
        "Background": "Spoken.\n\nTyped.",
        "Findings": "",
        "Decision": "",
    }


def test_the_sections_must_hold_what_was_dictated_in_the_templates_order():
    sections = {"Decision": ["Second."], "Background": ["First."]}
    assert t.sections_cover(SECTION_FIELDS, sections, ["First.", "Second."])
    assert not t.sections_cover(SECTION_FIELDS, sections, ["First.", "Second.", "Left out."])
    assert not t.sections_cover(SECTION_FIELDS, {}, ["Spoken."])


def test_the_preview_names_each_sections_box():
    from transcribe_api.jurisdiction_templates import preview_dictated_texts

    texts = preview_dictated_texts(SECTION_FIELDS)
    assert list(texts) == ["Background", "Findings", "Decision"]
    assert texts["Findings"].startswith("This is where the judge's dictation for “Findings of fact” goes.")


# No content controls in the document (DIAAT-437) -----------------------------------


def test_the_document_has_no_boxes_left_only_their_text(tmp_path):
    """Boxes in a line, in the header and in a table cell, one box grouping others and a
    building block (a page number) all leave their contents and nothing else."""
    grouped = (
        "<w:sdt><w:sdtPr><w:alias w:val='Parties'/></w:sdtPr><w:sdtContent>"
        f"<w:p><w:r><w:t>Between </w:t></w:r>{_sdt_xml(Sdt('Party1'))}</w:p>"
        "</w:sdtContent></w:sdt>"
    )
    row = (
        "<w:sdt><w:sdtPr><w:tag w:val='Row'/></w:sdtPr><w:sdtContent><w:tr><w:tc>"
        f"<w:p><w:r><w:t>For: </w:t></w:r>{_sdt_xml(Sdt('Party1Rep'))}</w:p>"
        "</w:tc></w:tr></w:sdtContent></w:sdt>"
    )
    page = (
        "<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery w:val='Page Numbers (Bottom of Page)'/>"
        "</w:docPartObj></w:sdtPr><w:sdtContent><w:p><w:fldSimple w:instr=' PAGE '>"
        "<w:r><w:t>1</w:t></w:r></w:fldSimple></w:p></w:sdtContent></w:sdt>"
    )
    data = _with_body_xml(
        grouped + _table(row) + page,
        make_template([[Sdt("JudgmentText")]], header=["Case Number: ", Sdt("Reference")]),
    )
    assert content_controls(data)
    texts = {"JudgmentText": "Granted.", "Party1": "A Smith", "Party1Rep": "Ms Counsel", "Reference": "1/2026"}

    document = t.fill_template(data, texts, tmp_path / "out.docx").read_bytes()

    assert content_controls(document) == {}
    assert document_text(document) == ["Granted.", "Between A Smith", "For: Ms Counsel", "1"]
    assert document_text(document, header_part(document)) == ["Case Number: 1/2026"]
    assert b'w:instr=" PAGE "' in zipfile.ZipFile(io.BytesIO(document)).read("word/document.xml")
    filled = Document(io.BytesIO(document))  # still a Word document python-docx reads
    assert filled.tables[0].cell(0, 0).text == "For: Ms Counsel"


def test_the_text_keeps_its_formatting_once_its_box_is_gone(tmp_path):
    data, fields = _framework_template()
    texts = _filled(
        fields,
        {"Issues": ["protection"]},
        _frameworks(FRAMEWORK_TITLES, {"protection": "**Protection claims**\n\nSection 82 of the *2002 Act*."}),
    )
    document = t.fill_template(data, texts, tmp_path / "out.docx").read_bytes()
    assert content_controls(document) == {}
    assert _runs(document, "Protection claims") == [("Protection claims", True, False)]
    assert _runs(document, "Section 82 of the 2002 Act.") == [
        ("Section 82 of the ", False, False),
        ("2002 Act", False, True),
        (".", False, False),
    ]


def test_the_style_of_a_box_paragraph_stays_with_its_text(tmp_path):
    document = Document()
    document.add_paragraph(style="Heading 1")._p.append(parse_xml(_sdt_xml(Sdt("Title"))))
    document.add_paragraph()._p.append(parse_xml(_sdt_xml(Sdt("JudgmentText"))))
    out = io.BytesIO()
    document.save(out)

    output = t.fill_template(out.getvalue(), {"Title": "Judgment", "JudgmentText": "Granted."}, tmp_path / "out.docx")

    filled = Document(str(output))
    assert [(p.text, p.style.name) for p in filled.paragraphs] == [("Judgment", "Heading 1"), ("Granted.", "Normal")]
    assert content_controls(output.read_bytes()) == {}


def _with_notes(data: bytes) -> bytes:
    """``data`` with a footnote and an endnote, each holding a box."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    rels = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    for kind, note in (("footnotes", "footnote"), ("endnotes", "endnote")):
        box = _sdt_xml(Sdt(f"{note.title()}Ref", placeholder=f"{note} text"))
        part = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:{kind} xmlns:w="{w}">'
            f'<w:{note} w:id="1"><w:p><w:r><w:t>See </w:t></w:r>{box}</w:p></w:{note}></w:{kind}>'
        )
        data = with_part(data, f"word/{kind}.xml", part.encode())
        data = replace_part(
            data,
            "word/_rels/document.xml.rels",
            lambda xml, kind=kind: xml.replace(
                b"</Relationships>",
                f'<Relationship Id="rId{kind}" Type="{rels}/{kind}" Target="{kind}.xml"/></Relationships>'.encode(),
            ),
        )
        data = replace_part(
            data,
            "[Content_Types].xml",
            lambda xml, kind=kind: xml.replace(
                b"</Types>",
                f'<Override PartName="/word/{kind}.xml" ContentType="application/vnd.openxmlformats-officedocument'
                f'.wordprocessingml.{kind}+xml"/></Types>'.encode(),
            ),
        )
    return data


def test_boxes_in_footnotes_and_endnotes_are_taken_out_too(tmp_path):
    data = _with_notes(make_template([[Sdt("JudgmentText")]]))
    assert set(content_controls(data)) == {"word/document.xml", "word/footnotes.xml", "word/endnotes.xml"}

    document = t.fill_template(data, {"JudgmentText": "Granted."}, tmp_path / "out.docx").read_bytes()

    assert content_controls(document) == {}
    assert document_text(document, "word/footnotes.xml") == ["See footnote text"]
    assert document_text(document, "word/endnotes.xml") == ["See endnote text"]
    Document(io.BytesIO(document))  # still opens


# Content lists --------------------------------------------------------------------------


def _documents_list() -> dict[str, cl.ContentList]:
    """A jurisdiction's own list, its items in the Legal Text Manager's order."""
    content: dict = {}
    lst = cl.add_list(
        content,
        cl.ListWrite(
            name="Documents",
            parts=[
                cl.PartWrite(name="Heading", kind="short_text"),
                cl.PartWrite(name="Text", kind="long_text"),
                cl.PartWrite(name="Pages", kind="lines"),
            ],
        ),
    )
    heading, text, pages = (p["id"] for p in lst["parts"])
    for title, values in (
        ("Bundle", {heading: "The bundle", text: "I read the **bundle**.", pages: ["1-20", "21-40"]}),
        ("Skeleton", {heading: "", text: "And the skeleton.", pages: ["41"]}),
        ("Old", {text: "Retired text."}),
    ):
        cl.add_item(content, lst["id"], cl.ItemWrite(title=title, values=values))
    old = content["lists"][0]["items"][2]
    cl.update_item(content, lst["id"], old["id"], cl.ItemWrite(title="Old", values=old["values"], retired=True))
    return cl.by_id(cl.content_lists(content))


DOCUMENTS = _documents_list()


def own_part(name: str) -> str:
    (own,) = DOCUMENTS.values()
    return next(p.id for p in own.parts if p.name == name)


def _documents_fields(**box):
    lists = DOCUMENTS
    (own,) = lists.values()
    question = t.TemplateField(tag="Docs", label="Documents", type="multi_select", content_list=own.id, required=False)
    printed = t.TemplateField(tag="DocsText", label="Documents text", type="from_list", question="Docs").model_copy(
        update=box
    )
    return lists, own, [question, printed, t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated")]


def _chosen_ids(own: cl.ContentList, *titles: str) -> list[str]:
    return [next(i.id for i in own.items if i.title == title) for title in titles]


def test_a_question_on_a_list_prints_the_titles_chosen_in_the_lists_order():
    lists, own, fields = _documents_fields()
    texts = _filled(fields, {"Docs": _chosen_ids(own, "Skeleton", "Bundle")}, lists)
    assert texts["Docs"] == "Bundle, Skeleton"
    assert texts["DocsText"] == "Bundle, Skeleton"  # a From a list box prints the titles unless set otherwise


@pytest.mark.parametrize(
    ("print_as", "printed"),
    [
        (None, "1-20, 21-40, 41"),
        ("lines", ["1-20", "21-40", "41"]),
        ("letters", ["(a) 1-20", "(b) 21-40", "(c) 41"]),
    ],
)
def test_a_box_prints_the_lines_of_the_items_chosen_as_it_says(print_as, printed):
    lists, own, fields = _documents_fields(part=own_part("Pages"), print_as=print_as)
    texts = _filled(fields, {"Docs": _chosen_ids(own, "Skeleton", "Bundle")}, lists)
    content = texts["DocsText"]
    assert (content if isinstance(content, str) else [p.shown_text for p in content]) == printed


def test_long_text_is_printed_with_its_formatting_under_a_bold_heading_with_text_before_it():
    lists, own, fields = _documents_fields(
        part=own_part("Text"), heading=own_part("Heading"), text_before="I considered:"
    )
    texts = _filled(fields, {"Docs": _chosen_ids(own, "Bundle", "Skeleton")}, lists)
    assert [(p.shown_text, p.bold) for p in texts["DocsText"]] == [
        ("I considered:", False),
        ("The bundle", True),
        ("I read the bundle.", False),
        ("And the skeleton.", False),  # no heading of its own: none printed
    ]


def test_a_retired_item_a_draft_chose_is_still_printed_but_not_offered():
    lists, own, fields = _documents_fields(part=own_part("Text"))
    texts = _filled(fields, {"Docs": _chosen_ids(own, "Old")}, lists)
    assert [p.shown_text for p in texts["DocsText"]] == ["Retired text."]


def test_with_nothing_chosen_a_box_prints_its_text_for_nothing_or_goes():
    lists, _, fields = _documents_fields(part=own_part("Text"), empty_text="No documents.")
    assert _filled(fields, {}, lists)["DocsText"] == "No documents."
    lists, _, fields = _documents_fields(part=own_part("Text"))
    assert "DocsText" not in _filled(fields, {}, lists)


def test_an_item_that_is_not_the_lists_cannot_be_chosen():
    lists, _, fields = _documents_fields()
    _, problems = t.check_values(fields, {"Docs": ["made-up"]}, lists)
    assert problems == ["“Documents” has a choice that is not one of its options."]


def test_a_list_or_part_the_jurisdiction_does_not_have_is_named():
    lists, _, fields = _documents_fields(part="gone", heading="gone too")
    assert t.list_problems(fields, list(lists.values()), judges_choose=False) == [
        "“Documents text” prints a part the list “Documents” no longer has: choose another.",
        "“Documents text” heads each item with a part the list “Documents” no longer has: choose another.",
    ]
    # A heading is the title or a short text: long text or lines cannot head an item.
    _, _, headed = _documents_fields(part=own_part("Text"), heading=own_part("Pages"))
    assert t.list_problems(headed, list(lists.values()), judges_choose=False) == [
        "“Documents text” heads each item with a part that is not short text: choose its title or a short text."
    ]
    elsewhere = [f.model_copy(update={"content_list": "other"}) if f.tag == "Docs" else f for f in fields]
    assert t.list_problems(elsewhere, list(lists.values()), judges_choose=False)[0] == (
        "“Documents” chooses from a list this jurisdiction does not have: choose one of its lists."
    )


def test_a_template_judges_choose_cannot_require_an_answer_from_an_empty_list():
    fields = [t.TemplateField(tag="Issues", label="Issues", type="multi_select", content_list=cl.LEGAL_FRAMEWORKS)]
    empty = list(_frameworks({}).values())
    assert t.list_problems(fields, empty, judges_choose=False) == []
    (problem,) = t.list_problems(fields, empty, judges_choose=True)
    assert problem.startswith("“Issues” must be answered, but the list “Legal frameworks” has nothing to choose from")


def test_a_paragraph_can_depend_on_an_item_chosen_and_names_one_the_list_no_longer_has(tmp_path):
    lists, own, fields = _documents_fields()
    bundle = _chosen_ids(own, "Bundle")[0]
    written = t.TemplateField(
        tag="DocsText",
        label="Documents text",
        type="written",
        rules=[t.AnswerRule(field="Docs", answer=bundle, text="The bundle was agreed.")],
    )
    fields = [fields[0], written, fields[2]]
    assert _filled(fields, {"Docs": [bundle]}, lists)["DocsText"] == "The bundle was agreed."
    assert "DocsText" not in _filled(fields, {"Docs": _chosen_ids(own, "Skeleton")}, lists)
    gone = [written.model_copy(update={"rules": [t.AnswerRule(field="Docs", answer="gone", text="x")]})]
    assert t.list_problems([fields[0], *gone], list(lists.values()), judges_choose=False) == [
        "Paragraph 1 of “Documents text” depends on an item the list “Documents” no longer has: choose another."
    ]


# Written text and long text --------------------------------------------------------------


def test_written_text_prints_always_with_what_benchnotes_knows_and_the_judges_answers():
    from datetime import date

    fields = [
        t.TemplateField(tag="Reference", label="Case number"),
        t.TemplateField(
            tag="Signed",
            label="Signed",
            type="written",
            rules=[t.AnswerRule(text="{{Judge}}, {{Jurisdiction}}, {{Today}} ({{Year}}): {{Reference}}")],
        ),
        t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated"),
    ]
    assert t.field_problems([], fields)[:1] == ["“Case number” (Reference) is not a box in the template: fields cannot be added."]
    texts = _filled(fields, {"Reference": "1/2026"}, judge_name="Judge Smith", today=date(2026, 3, 4))
    assert texts["Signed"] == "Judge Smith, Employment Tribunals (ET), 4 March 2026 (2026): 1/2026"


def test_a_question_tagged_like_a_built_in_value_prints_its_own_answer():
    fields = [
        t.TemplateField(tag="Judge", label="Judge"),
        t.TemplateField(tag="Signed", label="Signed", type="written", rules=[t.AnswerRule(text="By {{Judge}}")]),
    ]
    assert _filled(fields, {"Judge": "Judge Typed"}, judge_name="Judge Signed In")["Signed"] == "By Judge Typed"


def test_long_text_prints_a_paragraph_for_each_line_and_is_longer_than_short_text():
    fields = [t.TemplateField(tag="Reasons", label="Reasons", type="long_text")]
    texts = _filled(fields, {"Reasons": "First.\n\n Second. "})
    assert [p.text for p in texts["Reasons"]] == ["First.", "Second."]
    long = "x" * (t.MAX_TEXT_LENGTH + 1)
    assert t.check_values(fields, {"Reasons": long}, {})[1] == []
    short = [t.TemplateField(tag="Reasons", label="Reasons")]
    assert t.check_values(short, {"Reasons": long}, {})[1] == ["“Reasons” is too long."]


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-inf"])
def test_a_number_must_be_a_finite_number(value):
    fields = [t.TemplateField(tag="Count", label="Count", type="number")]
    assert t.check_values(fields, {"Count": value}, {})[1] == ["“Count” must be a number."]


def test_new_settings_are_stored_only_when_set_and_only_for_their_type():
    _, own, fields = _documents_fields(part=own_part("Pages"), print_as="lines", text_before=" ")
    question, printed, dictated = t.normalise_fields(fields)
    assert printed.stored() == {
        "tag": "DocsText",
        "label": "Documents text",
        "type": "from_list",
        "required": False,
        "options": [],
        "source": None,
        "question": "Docs",
        "part": own_part("Pages"),
        "print_as": "lines",
    }
    assert "content_list" not in dictated.stored()
    assert question.stored()["content_list"] == own.id


# DIAAT-526: "Other", the judge's own answer to a choice ---------------------------


def _ctx(lists=None):
    return t.FillContext(jurisdiction_name="IAC", year=2026, dictated_texts={}, lists=lists or {})


_LOCATIONS = ["Taylor House", "Field House"]


def test_other_is_kept_only_when_set_and_only_on_a_choice():
    one = t.TemplateField(tag="Location", label="Location", type="dropdown", options=_LOCATIONS, other=True)
    text = t.TemplateField(tag="Name", label="Name", other=True)
    assert one.stored()["other"] is True
    assert "other" not in t.TemplateField(tag="L", label="L", type="dropdown", options=["A"]).stored()
    normalised = t.normalise_fields([one, text])
    assert [f.other for f in normalised] == [True, False]
    assert "other" not in normalised[1].stored()


def test_a_choice_offering_other_takes_the_judges_own_text():
    one = t.TemplateField(tag="Location", label="Location", type="dropdown", options=_LOCATIONS, other=True)
    several = t.TemplateField(tag="Seen", label="Seen", type="multi_select", options=["Bundle", "Skeleton"], other=True)
    values = {"Location": " Hatton Cross ", "Seen": ["Skeleton", " A letter "]}
    kept, problems = t.check_values([one, several], values, {})
    assert problems == []
    assert kept == {"Location": "Hatton Cross", "Seen": ["Skeleton", "A letter"]}
    texts = t.box_text([one, several], kept, _ctx())
    # Typed options in the admin's order, the judge's own after them.
    assert texts == {"Location": "Hatton Cross", "Seen": "Skeleton, A letter"}
    # The predefined options are as before.
    kept, problems = t.check_values([one], {"Location": "Field House"}, {})
    assert (kept, problems) == ({"Location": "Field House"}, [])


def test_a_choice_without_other_still_refuses_an_answer_not_offered():
    one = t.TemplateField(tag="Location", label="Location", type="dropdown", options=_LOCATIONS)
    several = t.TemplateField(tag="Seen", label="Seen", type="multi_select", options=["Bundle"])
    _, problems = t.check_values([one, several], {"Location": "Hatton Cross", "Seen": ["Bundle", "Letter"]}, {})
    assert problems == [
        "“Location” has a choice that is not one of its options.",
        "“Seen” has a choice that is not one of its options.",
    ]


def test_other_takes_one_answer_of_the_judges_own_within_limits():
    several = t.TemplateField(tag="Seen", label="Seen", type="multi_select", options=["Bundle"], other=True)
    one = t.TemplateField(tag="Location", label="Location", type="dropdown", options=_LOCATIONS, other=True)
    _, problems = t.check_values([several, one], {"Seen": ["A", "B"], "Location": "x" * (t.MAX_OTHER_LENGTH + 1)}, {})
    assert problems == ["“Seen” can have only one answer of your own.", "“Location”: your own answer is too long."]
    _, problems = t.check_values([several], {"Seen": ["Bundle", "  "]}, {})
    assert problems == ["Enter your own answer for “Seen”, or choose one of its options."]


def test_other_on_a_content_list_prints_after_its_items_in_every_part():
    lists = _frameworks({"f1": "Refugee Convention", "f2": "Article 8"}, {"f1": "The Convention text."})
    question = t.TemplateField(
        tag="Issues", label="Issues", type="multi_select", content_list=cl.LEGAL_FRAMEWORKS, other=True
    )
    content = t.TemplateField(
        tag="Content", label="Content", type="from_list", required=False, question="Issues", part="content"
    )
    kept, problems = t.check_values([question, content], {"Issues": ["Statelessness", "f1"]}, lists)
    assert problems == []
    texts = t.box_text([question, content], kept, _ctx(lists))
    assert texts["Issues"] == "Refugee Convention, Statelessness"
    assert [p.text for p in texts["Content"]] == ["The Convention text.", "Statelessness"]


# DIAAT-525: options of up to 400 characters ---------------------------------------


def test_an_option_can_be_up_to_400_characters_on_either_choice():
    box = t.Box(key="Fees", label="Fee award", kind="text", options=[])
    dictated = t.Box(key="JudgmentText", label="Judgment text", kind="text", options=[])
    longest, longer = "x" * t.MAX_OPTION_LENGTH, "y" * (t.MAX_OPTION_LENGTH + 1)
    text = t.TemplateField(tag="JudgmentText", label="Judgment text", type="dictated", required=False)
    for kind in ("dropdown", "multi_select"):
        fees = t.TemplateField(tag="Fees", label="Fee award", type=kind, options=[longest, " " + longer + " "])
        assert fees.options == [longest, longer]
        assert t.field_problems([box, dictated], [fees, text]) == [
            "Option 2 of “Fee award” is 401 characters: an option can be up to 400."
        ]
        fees = fees.model_copy(update={"options": [longest]})
        assert t.field_problems([box, dictated], [fees, text]) == []


def test_an_empty_option_is_still_refused():
    with pytest.raises(ValueError, match="Each option must have some text."):
        t.TemplateField(tag="Fees", label="Fee award", type="dropdown", options=["A", "  "])


def test_written_text_can_depend_on_an_option_of_400_characters():
    longest = "x" * t.MAX_OPTION_LENGTH
    rule = t.AnswerRule(field="Fees", answer=longest, text="Costs follow.")
    fees = t.TemplateField(tag="Fees", label="Fee award", type="dropdown", options=[longest])
    written = t.TemplateField(tag="Costs", label="Costs", type="written", required=False, rules=[rule])
    text = t.TemplateField(tag="JudgmentText", label="Judgment text", type="dictated", required=False)
    boxes = [t.Box(key=k, label=k, kind="text", options=[]) for k in ("Fees", "Costs", "JudgmentText")]
    assert t.field_problems(boxes, [fees, written, text]) == []


def test_an_uploaded_word_dropdown_with_a_longer_item_is_kept_as_a_draft_to_fix():
    longer = "z" * (t.MAX_OPTION_LENGTH + 1)
    data = make_template(
        [[Sdt("Fees", "Fee award", kind="dropdown", options=["Short", longer])], [Sdt("JudgmentText", "Judgment text")]]
    )
    boxes = t.find_boxes(data)
    fields = [t.propose_field(b) for b in boxes]
    assert "Option 2 of “Fee award” is 401 characters: an option can be up to 400." in t.field_problems(boxes, fields)


# A field's optional group (DIAAT-563) ---------------------------------------------------------


def _fields_before_groups() -> list[t.TemplateField]:
    return [
        t.TemplateField(tag="Reference", label="Case number"),
        t.TemplateField(tag="HearingDate", label="Hearing date", type="date"),
        t.TemplateField(tag="Party1", label="Party 1", prefill="judge_name", hide_label=True),
        t.TemplateField(tag="Outcome", label="Outcome", type="dropdown", options=["Allowed", "Dismissed"]),
        t.TemplateField(tag="Party1Again", label="Party again", type="same_as", same_as="Party1", required=False),
        t.TemplateField(tag="JudgmentText", label="Judgment", type="dictated", required=False),
    ]


def test_a_template_with_no_groups_has_the_revision_it_had_before_groups_existed():
    """P-4: a revision computed on the code before this setting (same fields, same file) is
    still the revision, so no judge's draft says "the template changed"."""
    from transcribe_api.jurisdiction_templates import revision_of

    stored = [f.stored() for f in t.normalise_fields(_fields_before_groups())]

    assert all("group" not in f for f in stored)
    assert revision_of("a" * 64, stored) == "4334295bc0b85f2b5e8c49b9497280da"
    # A save that reads the stored fields back and stores them again changes nothing.
    again = [f.stored() for f in t.normalise_fields([t.TemplateField.model_validate(f) for f in stored])]
    assert again == stored


def test_a_field_saved_before_groups_is_read_with_no_group():
    old = {"tag": "Reference", "label": "Case number", "type": "text", "required": True, "options": [], "source": None}

    assert t.TemplateField.model_validate(old).group is None


def test_a_group_is_stripped_blank_means_none_and_it_is_stored_only_when_set():
    named, padded, blank = (
        t.TemplateField(tag="A", label="A", group="Parties"),
        t.TemplateField(tag="B", label="B", group="  The appeal  "),
        t.TemplateField(tag="C", label="C", group="   "),
    )

    assert named.stored()["group"] == "Parties"
    assert padded.group == "The appeal"
    assert blank.group is None
    assert "group" not in blank.stored()
    assert "group" not in t.TemplateField(tag="D", label="D").stored()
    with pytest.raises(ValueError, match="at most 64"):
        t.TemplateField(tag="E", label="E", group="x" * 65)


def test_a_grouped_template_round_trips_through_storage():
    fields = [
        t.TemplateField(tag="Reference", label="Case number", group="The case"),
        t.TemplateField(tag="Party1", label="Party 1", group="Parties"),
        t.TemplateField(tag="Party2", label="Party 2"),
    ]

    stored = [f.stored() for f in t.normalise_fields(fields)]
    read = [t.TemplateField.model_validate(f) for f in stored]

    assert [f.group for f in read] == ["The case", "Parties", None]
    assert [f.stored() for f in t.normalise_fields(read)] == stored


def test_a_group_applies_to_a_question_and_a_same_as_box_repeating_one_and_to_nothing_else():
    asked = ["text", "long_text", "date", "number", "yes_no", "dropdown", "multi_select"]
    fields = [
        t.TemplateField(tag=f"Q{i}", label=f"Q{i}", type=kind, options=["x"], group="G") for i, kind in enumerate(asked)
    ]
    fields += [
        t.TemplateField(tag="Written", label="Written", type="written", required=False, group="G"),
        t.TemplateField(tag="Dictated", label="Dictated", type="dictated", required=False, group="G"),
        t.TemplateField(tag="Known", label="Known", type="from_list", question="Q4", required=False, group="G"),
        t.TemplateField(tag="Again", label="Again", type="same_as", same_as="Q0", group="G"),
        t.TemplateField(tag="OfBenchNotes", label="BN", type="same_as", same_as="Written", group="G"),
        t.TemplateField(tag="Gone", label="Gone", type="same_as", same_as="Nothing", group="G"),
        t.TemplateField(tag="Itself", label="Itself", type="same_as", same_as="Itself", group="G"),
    ]

    kept = {f.tag: f.group for f in t.normalise_fields(fields)}

    assert all(kept[f"Q{i}"] == "G" for i in range(len(asked)))
    assert kept["Again"] == "G"
    assert {tag: kept[tag] for tag in ("Written", "Dictated", "Known", "OfBenchNotes", "Gone", "Itself")} == {
        tag: None for tag in ("Written", "Dictated", "Known", "OfBenchNotes", "Gone", "Itself")
    }


def test_a_same_as_copy_on_the_judges_form_is_in_its_own_boxs_group_not_the_questions():
    fields = [
        t.TemplateField(tag="Party1", label="Party 1", group="Claimant"),
        t.TemplateField(tag="Party2Again", label="Party again", type="same_as", same_as="Party1", group="Respondent"),
        t.TemplateField(tag="Plain", label="Plain", type="same_as", same_as="Party1"),
    ]

    asked = {f.tag: f.group for f in t.asked_fields(t.normalise_fields(fields))}

    assert asked == {"Party1": "Claimant", "Party2Again": "Respondent", "Plain": None}


def test_the_fields_kept_after_a_new_file_keep_their_group():
    boxes = [_pbox("Reference"), _pbox("Party1")]
    fields = [
        _pfield("Reference", group="The case"),
        _pfield("Party1", group="Parties"),
        _pfield("Dropped", group="Parties"),
    ]

    kept = t.merge_fields(boxes, fields)

    assert [(f.tag, f.group) for f in kept] == [("Reference", "The case"), ("Party1", "Parties")]


# Problem items: each problem with where to fix it (DIAAT-563) -------------------------------


def _pbox(tag: str, label: str | None = None) -> t.Box:
    return t.Box(key=tag, label=label or tag, kind="text")


def _pfield(tag: str, label: str | None = None, **settings) -> t.TemplateField:
    return t.TemplateField(tag=tag, label=label or tag, **settings)


_DICTATED = _pfield("JudgmentText", "Judgment text", type="dictated")
_QUESTION = _pfield("Attendance", "Appellant", type="dropdown", options=["Attended", "Did not attend"])


def _written(*rules: t.AnswerRule) -> t.TemplateField:
    return _pfield("Rule28", "Rule 28", type="written", required=False, rules=list(rules))


# (boxes, fields, expected (tag, setting, index, message) in order)
PROBLEM_CASES = {
    "linked twice": (
        [_pbox("A"), _pbox("JudgmentText")],
        [_pfield("A"), _pfield("A", "Again"), _DICTATED],
        [("A", "field", None, "“Again” is linked to the box A more than once.")],
    ),
    "box without a field": (
        [_pbox("A", "Case number"), _pbox("JudgmentText")],
        [_DICTATED],
        [("A", "field", None, "The box “Case number” (A) has no field linked to it.")],
    ),
    "field that is not a box": (
        [_pbox("JudgmentText")],
        [_pfield("Costs", "Costs awarded"), _DICTATED],
        [("Costs", "field", None, "“Costs awarded” (Costs) is not a box in the template: fields cannot be added.")],
    ),
    "no options": (
        [_pbox("Attendance"), _pbox("JudgmentText")],
        [_pfield("Attendance", "Appellant", type="dropdown"), _DICTATED],
        [("Attendance", "options", None, "“Appellant” needs at least one option, or a content list to choose from.")],
    ),
    "same option twice": (
        [_pbox("Attendance"), _pbox("JudgmentText")],
        [_pfield("Attendance", "Appellant", type="multi_select", options=["A", "A"]), _DICTATED],
        [("Attendance", "options", None, "“Appellant” has the same option twice.")],
    ),
    "from a list without a question": (
        [_pbox("Text"), _pbox("JudgmentText")],
        [_pfield("Text", "Printed", type="from_list", question=""), _DICTATED],
        [
            (
                "Text",
                "question",
                None,
                "Choose the question whose answers “Printed” prints: one that chooses from a list.",
            )
        ],
    ),
    "written without paragraphs": (
        [_pbox("Rule28", "Rule 28"), _pbox("JudgmentText")],
        [_written(), _DICTATED],
        [("Rule28", "rule", None, "Write the text BenchNotes prints in “Rule 28”.")],
    ),
    "paragraphs": (
        [_pbox("Rule28", "Rule 28"), _pbox("Attendance"), _pbox("JudgmentText")],
        [
            _written(
                t.AnswerRule(field="Gone", answer="1", text="Text."),
                t.AnswerRule(field="Attendance", answer="", text="Text."),
                t.AnswerRule(field="Attendance", answer="Absent", text="Text."),
                t.AnswerRule(text=""),
                t.AnswerRule(text="{{Nobody}}"),
            ),
            _QUESTION,
            _DICTATED,
        ],
        [
            (
                "Rule28",
                "rule",
                1,
                "Paragraph 1 of “Rule 28” depends on a question that is not a choose or yes/no question.",
            ),
            ("Rule28", "rule", 2, "Choose the answer of “Appellant” paragraph 2 of “Rule 28” depends on."),
            (
                "Rule28",
                "rule",
                3,
                "Paragraph 3 of “Rule 28” depends on an answer “Appellant” no longer has: choose another.",
            ),
            ("Rule28", "rule", 4, "Paragraph 4 of “Rule 28” has no text to print."),
            (
                "Rule28",
                "rule",
                5,
                "Paragraph 5 of “Rule 28” prints the answer to “Nobody”, which is not a question the judge answers.",
            ),
        ],
    ),
    "same as": (
        [_pbox(tag) for tag in ("Name", "Empty", "Self", "Gone", "Chain", "JudgmentText")],
        [
            _pfield("Name"),
            _pfield("Empty", type="same_as"),
            _pfield("Self", type="same_as", same_as="Self"),
            _pfield("Gone", type="same_as", same_as="Elsewhere"),
            _pfield("Chain", type="same_as", same_as="Gone"),
            _DICTATED,
        ],
        [
            ("Empty", "same_as", None, "Choose the box whose content “Empty” prints."),
            ("Self", "same_as", None, "“Self” cannot print the same as itself: choose another box."),
            (
                "Gone",
                "same_as",
                None,
                "“Gone” prints the same as Elsewhere, which is not a box of this template: choose another.",
            ),
            (
                "Chain",
                "same_as",
                None,
                "“Chain” prints the same as “Gone”, which is itself a copy: choose the box “Gone” prints the same as.",
            ),
        ],
    ),
    "no dictated text": (
        [_pbox("A")],
        [_pfield("A")],
        [(None, "dictated", None, "Link at least one box to the dictated text.")],
    ),
    "dictated text twice": (
        [_pbox("A"), _pbox("B")],
        [_pfield("A", "Judgment", type="dictated"), _pfield("B", " JUDGMENT", type="dictated")],
        [
            (
                None,
                "dictated",
                None,
                (
                    "Each box for the dictated text is a section judges choose by its name, so each needs its own:"
                    " “Judgment”, “JUDGMENT”."
                ),
            )
        ],
    ),
}


@pytest.mark.parametrize(("boxes", "fields", "expected"), PROBLEM_CASES.values(), ids=PROBLEM_CASES)
def test_each_problem_says_which_box_and_which_setting_fixes_it(boxes, fields, expected):
    items = t.field_problem_items(boxes, fields)

    assert [tuple(item) for item in items] == expected
    # The prose is the same words in the same order, so what the previous web release shows is unchanged.
    assert t.field_problems(boxes, fields) == [message for *_, message in expected]


def test_the_proposed_fields_of_a_template_have_no_problem_items():
    assert t.field_problem_items(*_proposed()) == []


def test_a_problem_in_the_content_lists_says_which_setting_fixes_it():
    lists, _, fields = _documents_fields(part="gone", heading="gone too")
    known = list(lists.values())

    items = t.list_problem_items(fields, known, judges_choose=False)

    assert [(i.tag, i.setting, i.index) for i in items] == [("DocsText", "question", None)] * 2
    assert [i.message for i in items] == t.list_problems(fields, known, judges_choose=False)
    elsewhere = [f.model_copy(update={"content_list": "other"}) if f.tag == "Docs" else f for f in fields]
    (first, *_) = t.list_problem_items(elsewhere, known, judges_choose=False)
    assert (first.tag, first.setting) == ("Docs", "list")
    empty = [_pfield("Issues", type="multi_select", content_list=cl.LEGAL_FRAMEWORKS)]
    (full,) = t.list_problem_items(empty, list(_frameworks({}).values()), judges_choose=True)
    assert (full.tag, full.setting) == ("Issues", "list")
    # A paragraph that depends on an item the list no longer has: the paragraph.
    lists, _own, fields = _documents_fields()
    written = _pfield("DocsText", "Documents text", type="written", rules=[t.AnswerRule(text="Always.")])
    gone = written.model_copy(update={"rules": [*written.rules, t.AnswerRule(field="Docs", answer="gone", text="x")]})
    (rule,) = t.list_problem_items([fields[0], gone], known, judges_choose=False)
    assert (rule.tag, rule.setting, rule.index) == ("DocsText", "rule", 2)


def test_a_template_saved_before_content_lists_is_checked_as_the_types_that_replace_its_own():
    boxes = [_pbox("Issues"), _pbox("Plain"), _pbox("JudgmentText")]
    legacy = [
        _pfield("Issues", type="legal_issues"),
        _pfield("Plain", type="benchnotes", source="answer_text"),
        _DICTATED,
    ]

    assert [(i.tag, i.setting) for i in t.field_problem_items(boxes, legacy)] == [("Plain", "rule")]


# DIAAT-563 (S-6.10): what is in a file, before anything is made from it ----------------------------------


def test_inspect_file_counts_the_boxes_by_kind_and_proposes_what_an_upload_would():
    from transcribe_api.jurisdiction_templates import inspect_file

    data = make_template(JUDGMENT)
    found = inspect_file(data, [], file_name="Some folder/ET judgment.docx")

    boxes = t.find_boxes(data)
    assert found["file_name"] == "Some folder/ET judgment.docx"
    assert found["size"] == len(data)
    assert found["name_suggestion"] == "ET judgment"
    assert found["boxes"] == [{"key": b.key, "label": b.label, "kind": b.kind, "count": b.count} for b in boxes]
    assert found["counts"] == {
        "text": sum(b.kind == "text" for b in boxes),
        "dropdown": sum(b.kind == "dropdown" for b in boxes),
        "date": sum(b.kind == "date" for b in boxes),
    }
    assert found["proposals"] == {f.tag: f.stored() for f in t.link_lists([t.propose_field(b) for b in boxes])}
    # How many are dictated sections, which the web says apart from the other text boxes.
    assert sum(p["type"] == "dictated" for p in found["proposals"].values()) == 1


def test_inspect_file_suggests_the_next_free_name_within_the_limit():
    from transcribe_api.jurisdiction_templates import MAX_NAME_LENGTH, inspect_file

    data = make_template([["Name: ", Sdt("Name")]])
    assert inspect_file(data, [], file_name="A.docx", taken_names={"A", "A (2)"})["name_suggestion"] == "A (3)"
    long = "x" * 300 + ".docx"
    suggestion = inspect_file(data, [], file_name=long, taken_names={"x" * MAX_NAME_LENGTH})["name_suggestion"]
    assert len(suggestion) == MAX_NAME_LENGTH and suggestion.endswith(" (2)")


def test_inspect_file_refuses_what_an_upload_refuses():
    from transcribe_api.jurisdiction_templates import inspect_file
    from transcribe_api.jurisdictions_admin import AdminError

    with pytest.raises(AdminError, match="no fill-in boxes"):
        inspect_file(make_template([["No boxes"]]), [], file_name="t.docx")
    with pytest.raises(AdminError):
        inspect_file(b"not a zip", [], file_name="t.docx")


# The filled document as blocks for the screen (DIAAT-563, D10) -----------------------


def _docx(build) -> bytes:
    document = Document()
    build(document)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def test_blocks_are_the_body_in_order_with_headings_lists_and_formatting():
    def build(document):
        document.add_heading("Reasons", level=2)
        paragraph = document.add_paragraph("The claim ")
        paragraph.add_run("succeeds").bold = True
        paragraph.add_run(" in ")
        paragraph.add_run("part").italic = True
        paragraph.add_run(".")
        document.add_paragraph("First", style="List Bullet")
        document.add_paragraph("(a) written label")
        document.add_paragraph("• written bullet")
        document.add_paragraph("   ")  # nothing to show

    result = docx_blocks.read_blocks(_docx(build))

    assert [b.as_dict() for b in result.blocks] == [
        {"kind": "heading", "level": 2, "text": "Reasons"},
        {
            "kind": "paragraph",
            "text": "The claim succeeds in part.",
            "runs": [
                {"text": "The claim "},
                {"text": "succeeds", "bold": True},
                {"text": " in "},
                {"text": "part", "italic": True},
                {"text": "."},
            ],
        },
        {"kind": "list_item", "level": 0, "text": "First"},
        {"kind": "list_item", "level": 0, "text": "(a) written label"},
        {"kind": "list_item", "level": 0, "text": "• written bullet"},
    ]
    assert result.truncated is False


def test_underline_and_runs_that_say_nothing_extra_are_kept_apart():
    def build(document):
        paragraph = document.add_paragraph()
        paragraph.add_run("one ")
        paragraph.add_run("two").underline = True
        plain = document.add_paragraph()
        plain.add_run("split ")
        plain.add_run("but plain")

    first, second = (b.as_dict() for b in docx_blocks.read_blocks(_docx(build)).blocks)

    assert first["runs"] == [{"text": "one "}, {"text": "two", "underline": True}]
    assert "runs" not in second  # nothing formatted: the text says it all


def test_a_numbered_paragraph_is_a_list_item_at_its_level():
    def build(document):
        item = document.add_paragraph("Nested")
        number = item._p.get_or_add_pPr().get_or_add_numPr()
        number.get_or_add_numId().val = 3
        number.get_or_add_ilvl().val = 2
        off = document.add_paragraph("Not numbered")
        off._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0

    nested, off = docx_blocks.read_blocks(_docx(build)).blocks

    assert (nested.kind, nested.level) == ("list_item", 2)
    assert off.kind == "paragraph"


def test_table_cells_are_flattened_to_rows_and_a_nested_table_follows_its_row():
    def build(document):
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "Name"
        table.cell(0, 1).text = "Role"
        table.cell(1, 0).text = ""  # a row with nothing in it
        inner = table.cell(0, 1).add_table(rows=1, cols=1)
        inner.cell(0, 0).text = "Inner"
        document.add_paragraph("After")

    blocks = [b.as_dict() for b in docx_blocks.read_blocks(_docx(build)).blocks]

    assert blocks == [
        {"kind": "table_row", "text": "Name | Role", "cells": ["Name", "Role"]},
        {"kind": "table_row", "text": "Inner", "cells": ["Inner"]},
        {"kind": "paragraph", "text": "After"},
    ]


def _tiny_png() -> bytes:
    """A 1 x 1 PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixel = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixel) + chunk(b"IEND", b"")


def test_headers_footers_images_hidden_and_deleted_text_are_not_in_the_blocks():
    def build(document):
        document.sections[0].header.paragraphs[0].text = "Header"
        document.sections[0].footer.paragraphs[0].text = "Footer"
        paragraph = document.add_paragraph("Shown")
        hidden = paragraph.add_run(" hidden")
        hidden.font.hidden = True
        picture = io.BytesIO(_tiny_png())
        document.add_paragraph().add_run().add_picture(picture)
        deleted = parse_xml(
            '<w:del xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" w:id="1" '
            'w:author="a"><w:r><w:delText>gone</w:delText></w:r></w:del>'
        )
        paragraph._p.append(deleted)

    blocks = docx_blocks.read_blocks(_docx(build)).blocks

    assert [b.text for b in blocks] == ["Shown"]


def test_a_line_break_and_a_tab_are_in_the_text_and_a_page_break_is_not():
    def build(document):
        paragraph = document.add_paragraph("one")
        paragraph.add_run().add_break()
        paragraph.add_run("two\tthree")
        paragraph.add_run().add_break(WD_BREAK.PAGE)

    (block,) = docx_blocks.read_blocks(_docx(build)).blocks

    assert block.text == "one\ntwo\tthree"


def test_a_block_level_box_is_read_like_the_body():
    def build(document):
        sdt = parse_xml(
            '<w:sdt xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:sdtContent>'
            "<w:p><w:r><w:t>In a box</w:t></w:r></w:p></w:sdtContent></w:sdt>"
        )
        document.element.body.insert(0, sdt)

    assert [b.text for b in docx_blocks.read_blocks(_docx(build)).blocks] == ["In a box"]


def test_text_over_the_cap_is_cut_at_a_block_and_says_so():
    def build(document):
        for text in ("a" * 40, "b" * 40, "c" * 40):
            document.add_paragraph(text)

    result = docx_blocks.read_blocks(_docx(build), max_bytes=100)

    assert [b.text[0] for b in result.blocks] == ["a", "b"]
    assert result.truncated is True
    # Counted in bytes of UTF-8, not characters.
    wide = docx_blocks.read_blocks(_docx(lambda d: d.add_paragraph("é" * 60)), max_bytes=100)
    assert (wide.blocks, wide.truncated) == ([], True)


def test_a_path_is_read_as_the_bytes_are(tmp_path):
    path = tmp_path / "x.docx"
    path.write_bytes(_docx(lambda d: d.add_paragraph("From a file")))

    assert [b.text for b in docx_blocks.read_blocks(path).blocks] == ["From a file"]

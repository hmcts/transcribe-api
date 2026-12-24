"""DIAAT-561 backend, D8: the transcript file, made from dialogue entries alone (documents/transcript_export.py).

The Word file is read back with python-docx, paragraph by paragraph, with its styles, language and properties.
Every transcript here is made up.
"""

from __future__ import annotations

from datetime import date
from io import BytesIO

import pytest
from docx import Document
from docx.oxml.ns import qn

from transcribe_api.documents import transcript_export as export
from transcribe_api.documents.transcript_export import (
    ExportDay,
    ExportRequest,
    ExportTimeout,
    ExportTooLarge,
    NothingToExport,
)
from transcribe_api.domain.models_recording import DialogueEntry, WordCorrection, WordInfo

NOT_OFFICIAL = "Generated automatically. This is not the official record."
EXPLANATION = "Passages marked [to check] had low recognition confidence and have not been checked."
THRESHOLD = 0.65


def _entry(text="Good morning.", speaker="Judge", start=5.0, confidence=0.9, **fields) -> DialogueEntry:
    return DialogueEntry(
        speaker=speaker, text=text, start_time=start, end_time=start + 2, confidence=confidence, **fields
    )


def _day(*entries, on=date(2026, 11, 2), number=1, recording=1, of=1) -> ExportDay:
    return ExportDay(on, number, recording, of, list(entries))


def _request(reference="PA/12345/2026", multi_date=False) -> ExportRequest:
    return ExportRequest(reference=reference, multi_date=multi_date, threshold=THRESHOLD)


def _docx(days, request=None, hearing_date=date(2026, 11, 2), **limits):
    return Document(BytesIO(export.build_docx(request or _request(), days, hearing_date, **limits)))


def _text(days, request=None, hearing_date=date(2026, 11, 2), **limits) -> list[str]:
    return export.build_txt(request or _request(), days, hearing_date, **limits).decode("utf-8").split("\n")


# The Word file --------------------------------------------------------------------------------------------


def test_the_word_file_is_a_title_the_reference_and_date_the_passages_and_the_line_that_it_is_not_the_record():
    document = _docx([_day(_entry("Good morning.", "Judge", 5.0), _entry("Thank you.", "Clerk", 3725.0))])

    assert [p.text for p in document.paragraphs] == [
        "Transcript",
        "Hearing reference: PA/12345/2026",
        "Hearing date: 2 November 2026",
        "[0:00:05] Judge: Good morning.",
        "[1:02:05] Clerk: Thank you.",
        NOT_OFFICIAL,
    ]
    assert [p.style.name for p in document.paragraphs][:2] == ["Title", "Normal"]


def test_a_passage_has_its_time_in_a_run_of_its_own_and_the_speaker_in_bold():
    document = _docx([_day(_entry("Good morning.", "Judge", 5.0))])

    passage = document.paragraphs[3]
    assert [(run.text, run.bold) for run in passage.runs] == [
        ("[0:00:05] ", None),
        ("Judge:", True),
        (" Good morning.", None),
    ]


def test_the_file_is_accessible_a_title_style_real_headings_the_language_and_no_table_or_image():
    days = [_day(_entry(), number=1), _day(_entry(), on=date(2026, 11, 3), number=2)]
    document = _docx(days, _request(multi_date=True), hearing_date=None)

    styles = {p.text: p.style.name for p in document.paragraphs}
    assert styles["Transcript"] == "Title"
    assert styles["Day 1: Monday 2 November 2026"] == "Heading 2"
    assert styles["Day 2: Tuesday 3 November 2026"] == "Heading 2"
    language = (
        document.styles.element.find(qn("w:docDefaults")).find(qn("w:rPrDefault")).find(qn("w:rPr")).find(qn("w:lang"))
    )
    assert language.get(qn("w:val")) == "en-GB"
    assert document.core_properties.language == "en-GB"
    assert document.tables == []
    assert len(document.inline_shapes) == 0


def test_the_headings_are_black_not_the_templates_blue():
    document = _docx([_day(_entry())], _request(multi_date=True), hearing_date=None)
    for name in ("Title", "Heading 2", "Heading 3"):
        assert str(document.styles[name].font.color.rgb) == "000000"


def test_the_files_properties_have_a_title_and_no_author():
    properties = _docx([_day(_entry())]).core_properties
    assert properties.title == "Transcript"
    assert (properties.author, properties.last_modified_by, properties.comments) == ("", "", "")


# What a passage says --------------------------------------------------------------------------------------


def test_a_passage_says_the_corrected_text_never_the_original():
    corrected = _entry("the original wording", corrected_text="the corrected wording")
    words = [WordInfo(text=w, start_time=0.0, end_time=1.0, confidence=0.9) for w in ("one", "two", "three")]
    by_word = _entry(
        "one two three",
        words=words,
        word_corrections=[WordCorrection(start_word_index=1, end_word_index=1, text="TWO", original_text="two")],
    )

    lines = _text([_day(corrected, by_word)])

    assert "[0:00:05] Judge: the corrected wording" in lines
    assert "[0:00:05] Judge: one TWO three" in lines
    assert not any("original wording" in line for line in lines)


def test_a_line_break_or_a_character_xml_refuses_in_the_text_does_not_break_the_file():
    entry = _entry("first\nsecond\x0bthird\x00 end", speaker="Judge\x01 Ivy")

    document = _docx([_day(entry)])

    assert "[0:00:05] Judge Ivy: first second third end" in [p.text for p in document.paragraphs]


def test_a_passage_with_no_speaker_has_no_colon():
    assert "[0:00:05] Good morning." in _text([_day(_entry(speaker=""))])


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (0, "0:00:00"),
        (5.9, "0:00:05"),
        (59, "0:00:59"),
        (60, "0:01:00"),
        (3599.9, "0:59:59"),
        (72000, "20:00:00"),
        (None, "0:00:00"),
    ],
)
def test_the_time_is_hours_minutes_seconds_from_the_start_of_the_recording(seconds, shown):
    assert export.clock(seconds) == shown


@pytest.mark.parametrize(
    ("count", "shown"),
    [
        (3, "[Automated announcement, heard 3 times]"),
        (1, "[Automated announcement, heard 1 time]"),
        (None, "[Automated announcement]"),
    ],
)
def test_an_announcement_is_one_line_with_its_time_not_its_words(count, shown):
    entry = _entry(
        "Please wait, the hearing will start soon.", speaker="Voice", kind="announcement", repeat_count=count
    )

    lines = _text([_day(entry)])

    assert f"[0:00:05] {shown}" in lines
    assert not any("Please wait" in line for line in lines)


def test_an_announcement_is_never_marked_to_check():
    entry = _entry("wait", kind="announcement", repeat_count=2, confidence=0.1)
    assert "[to check]" not in "\n".join(_text([_day(entry)]))


# Passages still to check ----------------------------------------------------------------------------------


def test_a_passage_still_to_check_ends_with_the_marker_and_the_footer_explains_it():
    lines = _text([_day(_entry("Sure of this.", confidence=0.9), _entry("Not sure of this.", confidence=0.4))])

    assert "[0:00:05] Judge: Sure of this." in lines
    assert "[0:00:05] Judge: Not sure of this. [to check]" in lines
    assert lines[-2] == f"{NOT_OFFICIAL} {EXPLANATION}"


def test_the_marker_is_text_in_the_word_file_too():
    document = _docx([_day(_entry("Not sure.", confidence=0.4))])
    assert document.paragraphs[-2].text == "[0:00:05] Judge: Not sure. [to check]"
    assert document.paragraphs[-1].text == f"{NOT_OFFICIAL} {EXPLANATION}"


def test_no_marker_and_one_sentence_when_nothing_is_to_check():
    lines = _text([_day(_entry(confidence=0.9))])
    assert "[to check]" not in "\n".join(lines)
    assert lines[-2] == NOT_OFFICIAL


def test_an_accepted_or_corrected_passage_is_not_marked():
    accepted = _entry("accepted", confidence=0.4, accepted=True)
    corrected = _entry("corrected", confidence=0.4, corrected_text="corrected text")

    text = "\n".join(_text([_day(accepted, corrected)]))

    assert "[to check]" not in text
    assert EXPLANATION not in text


def test_a_merged_passage_is_to_check_by_its_unreviewed_part():
    merged = _entry("merged text", confidence=0.9, merged=True, unreviewed_confidence=0.3)
    assert "[0:00:05] Judge: merged text [to check]" in _text([_day(merged)])


def test_the_threshold_is_the_one_given():
    entry = _entry(confidence=0.7)
    assert "[to check]" not in "\n".join(_text([_day(entry)]))
    stricter = ExportRequest(reference=None, multi_date=False, threshold=0.8)
    assert "[0:00:05] Judge: Good morning. [to check]" in _text([_day(entry)], stricter)


def test_the_marker_can_be_switched_off_with_one_constant(monkeypatch):
    monkeypatch.setattr(export, "MARK_LOW_CONFIDENCE", False)

    lines = _text([_day(_entry("Not sure.", confidence=0.1))])

    assert "[0:00:05] Judge: Not sure." in lines
    assert "[to check]" not in "\n".join(lines)
    assert lines[-2] == NOT_OFFICIAL


# The header and the days ----------------------------------------------------------------------------------


def test_no_reference_means_no_reference_line_not_a_blank_one():
    lines = _text([_day(_entry())], _request(reference=None))
    assert lines[:4] == ["Transcript", "", "Hearing date: 2 November 2026", "[0:00:05] Judge: Good morning."]


def test_a_blank_reference_is_no_reference():
    assert not [
        line for line in _text([_day(_entry())], _request(reference=None)) if line.startswith("Hearing reference")
    ]


def test_no_date_means_no_date_line():
    lines = _text([_day(_entry())], hearing_date=None)
    assert not [line for line in lines if line.startswith("Hearing date")]


def test_a_hearing_of_several_dates_has_a_separator_before_each_and_times_restart():
    days = [
        _day(_entry("First day.", start=5.0), on=date(2026, 11, 2), number=1),
        _day(_entry("Second day.", start=7.0), on=date(2026, 11, 3), number=2),
    ]

    lines = _text(days, _request(multi_date=True), hearing_date=None)

    assert lines[lines.index("Day 1: Monday 2 November 2026") :][:7] == [
        "Day 1: Monday 2 November 2026",
        "",
        "[0:00:05] Judge: First day.",
        "",
        "Day 2: Tuesday 3 November 2026",
        "",
        "[0:00:07] Judge: Second day.",
    ]


def test_a_single_date_hearing_has_no_separator():
    assert not [line for line in _text([_day(_entry())]) if line.startswith("Day ")]


def test_a_date_with_several_recordings_has_one_separator_and_each_recording_is_named_as_its_times_restart():
    days = [
        _day(_entry("Morning.", start=5.0), number=1, recording=1, of=2),
        _day(_entry("Afternoon.", start=9.0), number=1, recording=2, of=2),
    ]

    document = _docx(days, _request(multi_date=True), hearing_date=None)

    shown = [(p.text, p.style.name) for p in document.paragraphs[2:-1]]
    assert shown == [
        ("Day 1: Monday 2 November 2026", "Heading 2"),
        ("Recording 1 of 2", "Heading 3"),
        ("[0:00:05] Judge: Morning.", "Normal"),
        ("Recording 2 of 2", "Heading 3"),
        ("[0:00:09] Judge: Afternoon.", "Normal"),
    ]


def _morning_and_afternoon():
    return [
        _day(_entry("Morning.", start=5.0), number=1, recording=1, of=2),
        _day(_entry("Afternoon.", start=9.0), number=1, recording=2, of=2),
    ]


def test_one_date_with_several_recordings_names_each_one_in_the_text_file_though_there_is_no_day_separator():
    lines = [line for line in _text(_morning_and_afternoon()) if line]

    assert lines[lines.index("Hearing date: 2 November 2026") :][:6] == [
        "Hearing date: 2 November 2026",
        "Recording 1 of 2",
        "[0:00:05] Judge: Morning.",
        "Recording 2 of 2",
        "[0:00:09] Judge: Afternoon.",
        NOT_OFFICIAL,
    ]
    assert not [line for line in lines if line.startswith("Day ")]


def test_one_date_with_several_recordings_names_each_one_in_the_word_file_as_a_heading():
    document = _docx(_morning_and_afternoon())

    shown = [(p.text, p.style.name) for p in document.paragraphs[3:-1]]
    assert shown == [
        ("Recording 1 of 2", "Heading 3"),
        ("[0:00:05] Judge: Morning.", "Normal"),
        ("Recording 2 of 2", "Heading 3"),
        ("[0:00:09] Judge: Afternoon.", "Normal"),
    ]
    assert not [p for p in document.paragraphs if p.style.name == "Heading 2"]


def test_a_date_with_one_recording_has_no_recording_line():
    assert not [line for line in _text([_day(_entry())]) if line.startswith("Recording ")]


def test_a_day_with_no_passages_is_left_out_and_without_any_there_is_nothing_to_export():
    assert "Day 1: Monday 2 November 2026" not in "\n".join(
        _text([_day(number=1), _day(_entry(), number=2, on=date(2026, 11, 3))], _request(multi_date=True))
    )
    with pytest.raises(NothingToExport):
        export.build_txt(_request(), [_day()], date(2026, 11, 2))
    with pytest.raises(NothingToExport):
        export.build_docx(_request(), [], None)


def test_the_text_file_is_utf_8_lines():
    body = export.build_txt(_request("Ré/1"), [_day(_entry("Ça va — très bien."))], date(2026, 11, 2))

    assert body.decode("utf-8").startswith("Transcript\n\nHearing reference: Ré/1\nHearing date: 2 November 2026\n")
    assert "[0:00:05] Judge: Ça va — très bien." in body.decode("utf-8")
    assert body.endswith(b"\n")


@pytest.mark.parametrize(
    ("export_format", "media_type"), [("docx", export.DOCX_MEDIA_TYPE), ("txt", "text/plain; charset=utf-8")]
)
def test_the_media_type_follows_the_format(export_format, media_type):
    assert export.media_type(export_format) == media_type


# Limits ---------------------------------------------------------------------------------------------------


def test_more_passages_than_the_limit_is_too_large():
    days = [_day(_entry(), _entry()), _day(_entry(), number=2)]
    with pytest.raises(ExportTooLarge):
        export.build_txt(_request(), days, None, max_passages=2)
    assert export.build_txt(_request(), days, None, max_passages=3)


def test_the_days_are_taken_one_at_a_time_and_the_limit_stops_before_the_next_is_read():
    read: list[int] = []

    def days():
        for number in (1, 2, 3):
            read.append(number)
            yield _day(_entry(), _entry(), number=number)

    with pytest.raises(ExportTooLarge):
        export.build_txt(_request(), days(), None, max_passages=3)
    assert read == [1, 2]


def test_a_build_past_its_deadline_times_out():
    with pytest.raises(ExportTimeout):
        export.build_txt(_request(), [_day(_entry())], None, deadline=60.0, now=lambda: 61.0)


def test_a_build_within_its_deadline_is_made():
    assert export.build_txt(_request(), [_day(_entry())], None, deadline=60.0, now=lambda: 1.0)


# File name ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reference", "export_format", "expected"),
    [
        ("PA/12345/2026", "docx", "PA-12345-2026 transcript.docx"),
        ("PA/12345/2026", "txt", "PA-12345-2026 transcript.txt"),
        (None, "docx", "Hearing transcript.docx"),
        ("", "txt", "Hearing transcript.txt"),
        ("   ", "docx", "Hearing transcript.docx"),
        ('a\\b/c:d*e?f"g<h>i|j', "docx", "a-b-c-d-e-f-g-h-i-j transcript.docx"),
        ("ctrl\x00\x1f\x7fchars\nhere", "docx", "ctrl---chars-here transcript.docx"),
        ("many     spaces   here", "docx", "many spaces here transcript.docx"),
        ("..", "docx", "Hearing transcript.docx"),
        ("  .hidden. ", "docx", "hidden transcript.docx"),
        ("Ré/1", "docx", "Ré-1 transcript.docx"),
    ],
)
def test_the_file_name_is_the_reference_made_safe(reference, export_format, expected):
    assert export.file_name(reference, export_format) == expected


def test_the_reference_in_the_file_name_is_at_most_120_characters():
    name = export.file_name("x" * 500, "docx")
    assert name == "x" * 120 + " transcript.docx"


def test_the_content_disposition_has_an_ascii_fallback_and_the_real_name_encoded():
    header = export.content_disposition("Ré 1 transcript.docx")

    assert header == "attachment; filename=\"R_ 1 transcript.docx\"; filename*=UTF-8''R%C3%A9%201%20transcript.docx"
    header.encode("latin-1")


def test_a_quote_or_backslash_cannot_leave_the_filename_parameter():
    header = export.content_disposition('a"b\\c%d.docx')
    assert header.startswith('attachment; filename="a_b_c_d.docx";')


def test_party_names_are_visible_until_d12_decides_otherwise():
    assert export.party_names_visible(object()) is True

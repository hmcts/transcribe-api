"""A hearing's transcript as a Word or plain-text file (DIAAT-561 backend, D8).

Pure: dialogue entries in, bytes out. Nothing here reads a database or a request. The route
(``GET /api/v1/hearings/{id}/transcript-export``) turns each stored day into ``DialogueEntry`` objects exactly as
the Transcript page does (``_to_dialogue_entries``: stable ids, announcements applied or hidden), so the file and
the page cannot disagree, and hands them over one day at a time.

What the file says (D8, PROVISIONAL: owner product with users):

* a title, ``Hearing reference: ...`` and ``Hearing date: ...`` when they are known (never a blank line);
* for a hearing with more than one hearing date, a separator before each date (``Day 2: Tuesday 3 November 2026``);
  each recording's times restart from its own start (a start time is relative to that recording);
* each passage as ``[h:mm:ss] Speaker: text``: the corrected text, the speaker's current name;
* an automated announcement as one line, when announcements are recognised;
* a passage still to check ends with ``[to check]`` (``MARK_LOW_CONFIDENCE``);
* last, ``Generated automatically. This is not the official record.``

The Word file is made to be read by a screen reader: the title is the ``Title`` style, each day a ``Heading 2``, the
language is en-GB, no table, no image, and speaker, time and the low-confidence marker are text, never colour or
underline alone. The file's properties hold a title and no author.

Limits (the route's 413 and 503): ``MAX_PASSAGES`` passages in one export and ``TIME_LIMIT_SECONDS`` to build it.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from io import BytesIO
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import RGBColor
from docx.text.paragraph import Paragraph

from transcribe_api.stt.announcements import ANNOUNCEMENT

if TYPE_CHECKING:
    from transcribe_api.domain.models_recording import DialogueEntry

ExportFormat = Literal["docx", "txt"]

# TODO(copy): the marker and the sentence that explains it are plain words chosen by the build, for the product
# owner to confirm (D8: "whether low-confidence markers are exported ... for users to confirm"). Default: mark, do not
# drop (S-3.9: low-confidence status is not silently dropped). False: export clean text, with no marker and no
# second sentence.
MARK_LOW_CONFIDENCE = True
LOW_CONFIDENCE_MARKER = "[to check]"
TITLE = "Transcript"
# D8's wording.
NOT_OFFICIAL_RECORD = "Generated automatically. This is not the official record."
# TODO(copy): the build's wording, with the marker above.
MARKER_EXPLANATION = (
    f"Passages marked {LOW_CONFIDENCE_MARKER} had low recognition confidence and have not been checked."
)

MAX_PASSAGES = 200_000
TIME_LIMIT_SECONDS = 60.0
RETRY_AFTER_SECONDS = 30
LANGUAGE = "en-GB"

DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TXT_MEDIA_TYPE = "text/plain; charset=utf-8"

DEFAULT_FILE_STEM = "Hearing transcript"
_MAX_REFERENCE_LENGTH = 120
_UNSAFE_FILE_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
# What XML 1.0 (so a .docx) cannot carry; python-docx raises on them.
_INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff￾￿]")

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_CHECK_EVERY = 500


class ExportTooLarge(Exception):
    """More than ``MAX_PASSAGES`` passages in one request."""


class ExportTimeout(Exception):
    """Building the file took longer than ``TIME_LIMIT_SECONDS``."""


class NothingToExport(Exception):
    """None of the requested days has a transcript yet."""


def party_names_visible(jurisdiction: object) -> bool:
    """Whether the case reference (it can name the parties) may appear in the file and in its name.

    TODO(D12): hidden party names are deferred (needs information governance and the judiciary); when the setting
    exists this decides, per jurisdiction. Not built: always True, and the route already asks."""
    return True


@dataclass(frozen=True)
class ExportDay:
    """One recording day to export. ``entries`` are what the Transcript page shows for it."""

    on: date | None
    # The place of the day's date in the hearing (``DayPlace``): the n of ``Day n``, and which recording of its date
    # this is when a date has several.
    day_number: int
    recording_number: int
    recordings_on_day: int
    entries: Sequence[DialogueEntry]


@dataclass(frozen=True)
class ExportRequest:
    reference: str | None
    # Whether the hearing has more than one hearing date (day separators), not whether the export has.
    multi_date: bool
    # The low-confidence cutoff, as the job's accuracy figure uses it (0 to 1).
    threshold: float


@dataclass(frozen=True)
class _Line:
    kind: Literal["title", "reference", "date", "day", "recording", "passage", "footer"]
    text: str = ""
    time: str = ""
    speaker: str = ""


def long_date(on: date) -> str:
    return f"{on.day} {_MONTHS[on.month - 1]} {on.year}"


def day_heading(number: int, on: date | None) -> str:
    return f"Day {number}: {_WEEKDAYS[on.weekday()]} {long_date(on)}" if on else f"Day {number}"


def clock(seconds: float | None) -> str:
    """``h:mm:ss`` from the start of the recording (a 20-hour recording is ``20:00:00``)."""
    whole = max(0, int(seconds or 0))
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def _plain(text: str | None) -> str:
    """One line of text a file can hold: whitespace (a line break included) as single spaces, no character XML refuses."""
    return " ".join(_INVALID_XML_CHARS.sub(" ", text or "").split())


def _times_heard(count: int | None) -> str:
    return (
        "[Automated announcement]" if not count else f"[Automated announcement, heard {count} time{'s' * (count != 1)}]"
    )


def _is_to_check(entry: DialogueEntry, threshold: float) -> bool:
    confidence = entry.review_confidence()
    return confidence is not None and confidence < threshold


def _lines(
    request: ExportRequest,
    days: Iterable[ExportDay],
    *,
    deadline: float | None,
    max_passages: int,
    now: Callable[[], float],
) -> Iterator[_Line]:
    """The file as lines, in order. Takes the days one at a time, so a multi-day hearing's transcripts are never all in
    memory at once; raises ``ExportTooLarge``, ``ExportTimeout`` or, at the end of a request with no passage,
    ``NothingToExport``."""

    def check_time() -> None:
        if deadline is not None and now() > deadline:
            raise ExportTimeout

    yield _Line("title", TITLE)
    if request.reference:
        yield _Line("reference", f"Hearing reference: {_plain(request.reference)}")
    total = 0
    marked = False
    previous: ExportDay | None = None
    for day in days:
        check_time()
        total += len(day.entries)
        if total > max_passages:
            raise ExportTooLarge
        if not day.entries:
            continue
        if request.multi_date and (previous is None or day.day_number != previous.day_number):
            yield _Line("day", day_heading(day.day_number, day.on))
        # Times restart per recording, so a date with several recordings names each, with or without a day separator.
        if day.recordings_on_day > 1:
            yield _Line("recording", f"Recording {day.recording_number} of {day.recordings_on_day}")
        previous = day
        for position, entry in enumerate(day.entries):
            if position % _CHECK_EVERY == 0:
                check_time()
            time_text = f"[{clock(entry.start_time)}]"
            if entry.kind == ANNOUNCEMENT:
                yield _Line("passage", _times_heard(entry.repeat_count), time_text)
                continue
            text = _plain(entry.effective_text())
            if MARK_LOW_CONFIDENCE and _is_to_check(entry, request.threshold):
                text = f"{text} {LOW_CONFIDENCE_MARKER}".strip()
                marked = True
            yield _Line("passage", text, time_text, _plain(entry.speaker))
    if previous is None:
        raise NothingToExport
    yield _Line("footer", f"{NOT_OFFICIAL_RECORD} {MARKER_EXPLANATION}" if marked else NOT_OFFICIAL_RECORD)


def _with_date_line(lines: Iterator[_Line], hearing_date: date | None) -> Iterator[_Line]:
    """The ``Hearing date`` line goes after the reference, before the first passage; the header is written before
    the days are read, so it is inserted as the first body line is reached."""
    done = hearing_date is None
    for line in lines:
        if not done and line.kind not in ("title", "reference"):
            yield _Line("date", f"Hearing date: {long_date(hearing_date)}")  # type: ignore[arg-type]
            done = True
        yield line


def _docx_style(document, name: str) -> None:
    # The default template's blue headings are below 4.5:1 on white at this size.
    document.styles[name].font.color.rgb = RGBColor(0, 0, 0)


def _set_language(document) -> None:
    defaults = document.styles.element.find(qn("w:docDefaults"))
    run_defaults = defaults.find(qn("w:rPrDefault")).find(qn("w:rPr"))
    language = run_defaults.find(qn("w:lang"))
    if language is None:
        language = OxmlElement("w:lang")
        run_defaults.append(language)
    language.set(qn("w:val"), LANGUAGE)
    language.set(qn("w:eastAsia"), LANGUAGE)


def _new_document():
    document = Document()
    _set_language(document)
    for style in ("Title", "Heading 2", "Heading 3"):
        _docx_style(document, style)
    properties = document.core_properties
    properties.title = TITLE
    properties.author = ""
    properties.last_modified_by = ""
    properties.comments = ""
    properties.subject = ""
    properties.keywords = ""
    properties.language = LANGUAGE
    properties.created = properties.modified = datetime.now(UTC).replace(tzinfo=None)
    return document


def _paragraph(document, section, style: str | None = None) -> Paragraph:
    """A new paragraph at the end of the body, before its section properties. python-docx's own
    ``add_paragraph`` looks for those among all the body's children each time, which is quadratic: seconds
    for a 12,000-passage day."""
    element = OxmlElement("w:p")
    section.addprevious(element)
    paragraph = Paragraph(element, document._body)
    if style:
        paragraph.style = style
    return paragraph


def build_docx(
    request: ExportRequest,
    days: Iterable[ExportDay],
    hearing_date: date | None = None,
    *,
    deadline: float | None = None,
    max_passages: int | None = None,
    now: Callable[[], float] = time.monotonic,
) -> bytes:
    document = _new_document()
    section = document.element.body.sectPr
    for line in _with_date_line(
        _lines(request, days, deadline=deadline, max_passages=max_passages or MAX_PASSAGES, now=now), hearing_date
    ):
        if line.kind == "title":
            _paragraph(document, section, "Title").add_run(line.text)
        elif line.kind == "day":
            _paragraph(document, section, "Heading 2").add_run(line.text)
        elif line.kind == "recording":
            _paragraph(document, section, "Heading 3").add_run(line.text)
        elif line.kind == "passage":
            paragraph = _paragraph(document, section)
            paragraph.add_run(f"{line.time} ")
            if line.speaker:
                paragraph.add_run(f"{line.speaker}:").bold = True
                paragraph.add_run(f" {line.text}")
            else:
                paragraph.add_run(line.text)
        else:
            _paragraph(document, section).add_run(line.text)
    out = BytesIO()
    document.save(out)
    return out.getvalue()


def build_txt(
    request: ExportRequest,
    days: Iterable[ExportDay],
    hearing_date: date | None = None,
    *,
    deadline: float | None = None,
    max_passages: int | None = None,
    now: Callable[[], float] = time.monotonic,
) -> bytes:
    out: list[str] = []
    for line in _with_date_line(
        _lines(request, days, deadline=deadline, max_passages=max_passages or MAX_PASSAGES, now=now), hearing_date
    ):
        if line.kind in ("day", "recording"):
            out.extend(("", line.text, ""))
        elif line.kind == "footer":
            out.extend(("", line.text))
        elif line.kind == "passage":
            out.append(f"{line.time} {line.speaker}: {line.text}" if line.speaker else f"{line.time} {line.text}")
        else:
            out.append(line.text)
            if line.kind == "title":
                out.append("")
    return ("\n".join(out) + "\n").encode("utf-8")


def build(
    export_format: ExportFormat,
    request: ExportRequest,
    days: Iterable[ExportDay],
    hearing_date: date | None = None,
    **limits,
) -> bytes:
    builder = build_docx if export_format == "docx" else build_txt
    return builder(request, days, hearing_date, **limits)


def media_type(export_format: ExportFormat) -> str:
    return DOCX_MEDIA_TYPE if export_format == "docx" else TXT_MEDIA_TYPE


def file_name(reference: str | None, export_format: ExportFormat) -> str:
    """``<reference> transcript.docx``: the reference with what a file name cannot hold (``\\ / : * ? " < > |`` and
    control characters) replaced by ``-``, runs of spaces made one, at most 120 characters; ``Hearing transcript``
    when there is no reference."""
    stem = _UNSAFE_FILE_NAME_CHARS.sub("-", reference or "")
    stem = " ".join(stem.split())[:_MAX_REFERENCE_LENGTH].strip(" .")
    return f"{stem} transcript.{export_format}" if stem else f"{DEFAULT_FILE_STEM}.{export_format}"


def content_disposition(name: str) -> str:
    """``attachment`` with an ASCII fallback and the real name percent-encoded (RFC 6266)."""
    fallback = "".join(c if " " <= c <= "~" and c not in '"\\%' else "_" for c in name)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"

"""What a recording's file name says about it (DIAAT-459).

HMCTS's hearing recorders name a recording as the Hearing Recording Service reads it (hmcts/em-hrs-ingestor,
FilenameParser): the case, then when the recording started in UTC, then the index of the file within the
recording, from 0, as in ``audiostream0000_ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4``.
A copy a browser saved twice (``… (1).mp4``) is read as the file it copies. A name in any other shape says
nothing, and is never an error. transcribe-web reads the same names for its upload form
(lib/recording/recording-name.ts): keep the two alike.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

_MAX_NAME_LENGTH = 1024
# A recorder's name gives a year of this century; an earlier one is not a time it recorded at.
_EARLIEST_YEAR = 2000
_STARTED_AND_FILE = re.compile(
    r"_(\d{4}-\d{2}-\d{2}-\d{2}\.\d{2}\.\d{2}\.\d{3})-UTC_(\d{1,3})(?: \(\d{1,3}\))?(?:\.[A-Za-z0-9]{1,5})?\Z",
    re.ASCII | re.IGNORECASE,
)
# The case before the start time: a service code, then a location code where there is one, then the case number.
# Only printable ASCII without spaces is read so: a name a person typed, such as "Smith-v-Home Office", is not.
_SERVICE_THEN_CASE = re.compile(r"[A-Za-z0-9]+-([!-~]+)", re.ASCII)
_LOCATION_THEN_CASE = re.compile(r"\d{3,4}-(.+)", re.ASCII)
_NUMBER_AND_YEAR = re.compile(r"(\d+)-((?:19|20)\d{2})", re.ASCII)
_EXTENSION = re.compile(r"\.[^.]+\Z")


@dataclass(frozen=True)
class RecordingName:
    started_at: datetime
    file_index: int


def _recorders_name(file_name: object) -> tuple[str, re.Match[str]] | None:
    if not isinstance(file_name, str) or len(file_name) > _MAX_NAME_LENGTH:
        return None
    base = re.split(r"[\\/]", file_name)[-1]
    match = _STARTED_AND_FILE.search(base)
    return (base, match) if match is not None else None


def read_recording_name(file_name: object) -> RecordingName | None:
    named = _recorders_name(file_name)
    if named is None:
        return None
    match = named[1]
    try:
        started = datetime.strptime(match.group(1), "%Y-%m-%d-%H.%M.%S.%f")
    except ValueError:
        return None
    if started.year < _EARLIEST_YEAR:
        return None
    return RecordingName(started.replace(tzinfo=UTC), int(match.group(2)))


def case_number_named_in(file_name: object) -> str | None:
    """The case number in a recorder's name, as a tribunal writes it: digits and a year read ``1234567/2024``; any
    other case number as the name has it. None for a name in any other shape, or one with no case before the time."""
    named = _recorders_name(file_name)
    if named is None or read_recording_name(file_name) is None:
        return None
    base, match = named
    case = _SERVICE_THEN_CASE.fullmatch(base[: match.start()].split("_")[-1])
    if case is None:
        return None
    number = case.group(1)
    if _NUMBER_AND_YEAR.fullmatch(number) is None and (located := _LOCATION_THEN_CASE.fullmatch(number)):
        number = located.group(1)
    if digits_and_year := _NUMBER_AND_YEAR.fullmatch(number):
        return f"{digits_and_year.group(1)}/{digits_and_year.group(2)}"
    return number


def automatic_case_reference(file_name: str) -> str:
    """The case reference transcribe-web made from a file's name before a judge could type one: the name without its
    extension, each ``_`` a ``/``."""
    return _EXTENSION.sub("", file_name).replace("_", "/")


def shown_case_reference(stored: object, file_names: Iterable[object]) -> object:
    """A case reference as it is shown. One made from a recorder's name before a judge could type one shows the case
    number in the name; one a judge typed shows as typed."""
    if not isinstance(stored, str):
        return stored
    for name in file_names:
        if isinstance(name, str) and len(name) <= _MAX_NAME_LENGTH and stored == automatic_case_reference(name):
            return case_number_named_in(name) or stored
    return stored

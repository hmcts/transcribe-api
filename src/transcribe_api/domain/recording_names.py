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
from dataclasses import dataclass
from datetime import UTC, datetime

_MAX_NAME_LENGTH = 1024
# A recorder's name gives a year of this century; an earlier one is not a time it recorded at.
_EARLIEST_YEAR = 2000
_STARTED_AND_FILE = re.compile(
    r"_(\d{4}-\d{2}-\d{2}-\d{2}\.\d{2}\.\d{2}\.\d{3})-UTC_(\d{1,3})(?: \(\d{1,3}\))?(?:\.[A-Za-z0-9]{1,5})?\Z",
    re.ASCII | re.IGNORECASE,
)


@dataclass(frozen=True)
class RecordingName:
    started_at: datetime
    file_index: int


def read_recording_name(file_name: object) -> RecordingName | None:
    if not isinstance(file_name, str) or len(file_name) > _MAX_NAME_LENGTH:
        return None
    match = _STARTED_AND_FILE.search(re.split(r"[\\/]", file_name)[-1])
    if match is None:
        return None
    try:
        started = datetime.strptime(match.group(1), "%Y-%m-%d-%H.%M.%S.%f")
    except ValueError:
        return None
    if started.year < _EARLIEST_YEAR:
        return None
    return RecordingName(started.replace(tzinfo=UTC), int(match.group(2)))

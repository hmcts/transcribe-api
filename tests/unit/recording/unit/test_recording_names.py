"""DIAAT-459: what a recording's file name says (domain/recording_names.py). Made-up names only."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from transcribe_api.domain.recording_names import RecordingName, read_recording_name

STARTED = datetime(2026, 12, 1, 14, 5, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("audiostream0000_ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4", RecordingName(STARTED, 0)),
        ("audiostream0000/ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4", RecordingName(STARTED, 0)),
        ("ABC1-1234567-2024_2026-12-01-14.05.30.000-UTC_2.mp3", RecordingName(STARTED, 2)),
        ("any case at all_2026-12-01-14.05.30.000-UTC_12.wav", RecordingName(STARTED, 12)),
        ("ABC1-000-1234567-2024_2026-12-01-14.05.30.000-utc_0.M4A", RecordingName(STARTED, 0)),
        ("ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0", RecordingName(STARTED, 0)),
        ("ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0 (1).mp4", RecordingName(STARTED, 0)),
        (
            r"C:\Users\judge\Downloads\ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_1.mp4",
            RecordingName(STARTED, 1),
        ),
        ("_2026-12-01-14.05.30.999-UTC_0.ogg", RecordingName(STARTED.replace(microsecond=999000), 0)),
        ("x" * 900 + "_2026-12-01-14.05.30.000-UTC_0.mp4", RecordingName(STARTED, 0)),
    ],
)
def test_a_name_as_the_recorders_write_it_says_when_and_which_file(name, expected):
    assert read_recording_name(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "clean.wav",
        "PA_50123_2024_hearing.mp3",
        "Day 2 afternoon.m4a",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000_0.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-BST_0.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-GMT_0.mp4",
        "ABC1-000-1234567-2024_0001-01-01-00.00.00.000-UTC_0.mp4",
        "ABC1-000-1234567-2024_0050-06-01-10.00.00.000-UTC_0.mp4",
        "ABC1-000-1234567-2024_1999-12-31-23.59.59.999-UTC_0.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_\u0663.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30-UTC_0.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.783000-UTC_0.mp4",
        "ABC1-000-1234567-2024_26-12-01-14.05.30.000-UTC_0.mp4",
        "ABC1-000-1234567-2024_2026-02-30-14.05.30.000-UTC_0.mp4",
        "ABC1-000-1234567-2024_2026-12-01-24.05.30.000-UTC_0.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_1234.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0_copy.mp4",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4.part.download",
        "ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4\n",
        "2026-12-01-14.05.30.000-UTC_0.mp4",
        "x" * 1000 + "_2026-12-01-14.05.30.000-UTC_0.mp4",
        "",
        None,
        12,
        {"name": "ABC1_2026-12-01-14.05.30.000-UTC_0.mp4"},
    ],
)
def test_any_other_name_says_nothing(name):
    assert read_recording_name(name) is None


def test_a_long_run_of_almost_matching_text_is_read_quickly():
    name = "_2026-12-01-14.05.30.000-UTC" * 36 + ".mp4"
    assert len(name) < 1024
    assert read_recording_name(name) is None

"""DIAAT-459: what a recording's file name says (domain/recording_names.py), and the case reference a hearing
shows. Made-up names only."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from transcribe_api.domain.recording_names import (
    RecordingName,
    automatic_case_reference,
    case_number_named_in,
    read_recording_name,
    shown_case_reference,
)

STARTED = datetime(2026, 12, 1, 14, 5, 30, tzinfo=UTC)
RECORDED = "audiostream0000_ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0.mp4"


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


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (RECORDED, "1234567/2024"),
        ("ABC1-1234567-2024_2026-12-01-14.05.30.000-UTC_2.mp3", "1234567/2024"),
        ("ABC1-0001-1234-2024_2026-12-01-14.05.30.000-UTC_0.mp4", "1234/2024"),
        ("ABC1-000-12345_2026-12-01-14.05.30.000-UTC_0.mp4", "12345"),
        ("ABC1-000-AB-12345_2026-12-01-14.05.30.000-UTC_0.mp4", "AB-12345"),
        ("ABC1-000-1234_2026-12-01-14.05.30.000-UTC_0.mp4", "1234"),
        ("ABC1-000-1234567-1999_2026-12-01-14.05.30.000-UTC_0.mp4", "1234567/1999"),
        ("ABC1-000-12345-1850_2026-12-01-14.05.30.000-UTC_0.mp4", "12345-1850"),
        ("ABC1-XY-12345-2024_2026-12-01-14.05.30.000-UTC_0.mp4", "XY-12345-2024"),
        ("ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0 (1).mp4", "1234567/2024"),
        (r"C:\Users\judge\Downloads\ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_1.mp4", "1234567/2024"),
    ],
)
def test_the_case_number_in_a_recorders_name_is_written_as_a_tribunal_writes_it(name, expected):
    assert case_number_named_in(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "any case at all_2026-12-01-14.05.30.000-UTC_12.wav",
        "_2026-12-01-14.05.30.999-UTC_0.ogg",
        "ABC1_2026-12-01-14.05.30.000-UTC_0.mp4",
        "ABC1-_2026-12-01-14.05.30.000-UTC_0.mp4",
        "x" * 900 + "_2026-12-01-14.05.30.000-UTC_0.mp4",
        "ABC1-000-1234567-2024_2026-02-30-14.05.30.000-UTC_0.mp4",
        "ABC1-000-1234567-2024.mp4",
        "PA_50123_2024_hearing.mp3",
        "x" * 1000 + "_2026-12-01-14.05.30.000-UTC_0.mp4",
        None,
    ],
)
def test_a_name_with_no_case_before_a_start_time_names_no_case_number(name):
    assert case_number_named_in(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "Smith-v-Home Office_2026-12-01-14.05.30.000-UTC_0.mp4",
        "ABC1-000-1234567-2024 copy_2026-12-01-14.05.30.000-UTC_0.mp4",
        "ABC1-000-Müller-2024_2026-12-01-14.05.30.000-UTC_0.mp4",
        "ABC1-000-1234567\u00a02024_2026-12-01-14.05.30.000-UTC_0.mp4",
    ],
)
def test_a_case_with_a_space_or_a_character_outside_ascii_is_not_a_recorders(name):
    assert case_number_named_in(name) is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (RECORDED, "audiostream0000/ABC1-000-1234567-2024/2026-12-01-14.05.30.000-UTC/0"),
        ("ABC1-000-1234567-2024_2026-12-01-14.05.30.000-UTC_0", "ABC1-000-1234567-2024/2026-12-01-14.05.30"),
        ("PA_50123_2024_hearing.mp3", "PA/50123/2024/hearing"),
        ("two.dots.wav", "two.dots"),
        ("clean", "clean"),
    ],
)
def test_the_reference_made_from_a_name_before_one_could_be_typed_is_the_name_less_its_extension_with_slashes(
    name, expected
):
    assert automatic_case_reference(name) == expected


@pytest.mark.parametrize(
    ("stored", "names", "shown"),
    [
        (automatic_case_reference(RECORDED), [RECORDED], "1234567/2024"),
        (automatic_case_reference(RECORDED), [None, "other.mp3", RECORDED], "1234567/2024"),
        ("Typed by the judge", [RECORDED], "Typed by the judge"),
        ("ABC1-000-1234567-2024", [RECORDED], "ABC1-000-1234567-2024"),
        ("PA/50123/2024/hearing", ["PA_50123_2024_hearing.mp3"], "PA/50123/2024/hearing"),
        (
            "any case at all/2026-12-01-14.05.30.000-UTC/12",
            ["any case at all_2026-12-01-14.05.30.000-UTC_12.wav"],
            "any case at all/2026-12-01-14.05.30.000-UTC/12",
        ),
        (automatic_case_reference("x" * 1000 + ".mp4"), ["x" * 1000 + ".mp4"], "x" * 1000),
        ("anything", [], "anything"),
        (
            "Smith-v-Home Office/2026-12-01-14.05.30.000-UTC/0",
            ["Smith-v-Home Office_2026-12-01-14.05.30.000-UTC_0.mp4"],
            "Smith-v-Home Office/2026-12-01-14.05.30.000-UTC/0",
        ),
        (None, [RECORDED], None),
        (12, [RECORDED], 12),
    ],
)
def test_a_reference_made_from_a_recorders_name_shows_its_case_number_and_any_other_shows_as_it_is(
    stored, names, shown
):
    assert shown_case_reference(stored, names) == shown

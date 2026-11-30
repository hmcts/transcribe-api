"""DIAAT-365: code that exists only for local development or testing stays out of the service's own source
(`src/transcribe_api`), the only code the image ships. Each entry names something that now lives outside
`src/`, and finding it there again fails the build."""

import re
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "src" / "transcribe_api"

TEST_ONLY_CODE = {
    "the mock Speech backend (charts/transcribe-api/files/speech_stub.py stands in for Azure Speech)": re.compile(
        r"SPEECH_BACKEND|mock://"
    ),
}


def occurrences(pattern: re.Pattern, source: Path = SOURCE) -> list[str]:
    return [
        f"{path.relative_to(source)}:{number}"
        for path in sorted(source.rglob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if pattern.search(line)
    ]


@pytest.mark.parametrize("what", sorted(TEST_ONLY_CODE))
def test_the_service_source_holds_no_test_only_code(what):
    assert occurrences(TEST_ONLY_CODE[what]) == [], f"{what} is back in src/transcribe_api"


def test_the_check_finds_what_it_looks_for(tmp_path):
    (tmp_path / "settings.py").write_text('SPEECH_BACKEND: str = "azure"\nPREFIX = "mock://batch-jobs/"\n')

    (pattern,) = TEST_ONLY_CODE.values()
    assert occurrences(pattern, tmp_path) == ["settings.py:1", "settings.py:2"]

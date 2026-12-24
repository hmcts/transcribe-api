"""DIAAT-365: code that exists only for local development or testing stays out of the service's own source
(`src/transcribe_api`), the only code the image ships. Each entry names something that now lives outside
`src/`, and finding it there again fails the build."""

import re
from collections import Counter
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "src" / "transcribe_api"

TEST_ONLY_CODE = {
    "the mock Speech backend (charts/transcribe-api/files/speech_stub.py stands in for Azure Speech)": (
        re.compile(r"SPEECH_BACKEND|mock://"),
        'SPEECH_BACKEND: str = "azure"\nPREFIX = "mock://batch-jobs/"\n',
    ),
    "local audio storage (Azurite stands in for Azure Blob Storage, locally and in PR previews)": (
        re.compile(r"AUDIO_STORAGE_BACKEND|LOCAL_AUDIO|local_storage|local-audio"),
        'AUDIO_STORAGE_BACKEND: str = "azure"\nfrom transcribe_api.stt import local_storage\n',
    ),
}

# The switches on ENVIRONMENT=local that DIAAT-365 leaves in place (sign-in without Entra among them), by file.
# Nothing new joins them: a switch added or removed changes these counts on purpose.
LOCAL_ENVIRONMENT_SWITCHES = {
    "api/app.py": 3,
    "api/routes_dictation.py": 5,
    "api/routes_recording.py": 1,
    "domain/auth/app_token.py": 2,
    "domain/auth/token_auth.py": 1,
    # NON_PRODUCTION_ENVIRONMENTS: the D38 allow-list of environments where the retention-dependent
    # storage is on without HEARING_RETENTION_AGREED. A name in a set, not a switch on the environment.
    "domain/feature_flags.py": 1,
    "runtime/security.py": 1,
    "runtime/settings_dictation.py": 3,
    "runtime/settings_recording.py": 1,
}
LOCAL_ENVIRONMENT = re.compile(r"""["']local["']""")


def occurrences(pattern: re.Pattern, source: Path = SOURCE) -> list[str]:
    return [
        f"{path.relative_to(source)}:{number}"
        for path in sorted(source.rglob("*.py"))
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if pattern.search(line)
    ]


@pytest.mark.parametrize("what", sorted(TEST_ONLY_CODE))
def test_the_service_source_holds_no_test_only_code(what):
    pattern, _ = TEST_ONLY_CODE[what]

    assert occurrences(pattern) == [], f"{what} is back in src/transcribe_api"


@pytest.mark.parametrize("what", sorted(TEST_ONLY_CODE))
def test_the_check_finds_what_it_looks_for(what, tmp_path):
    pattern, reintroduced = TEST_ONLY_CODE[what]
    (tmp_path / "settings.py").write_text(reintroduced)

    assert occurrences(pattern, tmp_path) == ["settings.py:1", "settings.py:2"]


def test_no_new_code_switches_on_the_local_environment():
    lines = occurrences(LOCAL_ENVIRONMENT)

    assert Counter(line.rsplit(":", 1)[0] for line in lines) == LOCAL_ENVIRONMENT_SWITCHES, (
        f"the lines of src/transcribe_api that name the local environment have changed: {lines}"
    )

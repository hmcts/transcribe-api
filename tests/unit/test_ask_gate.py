"""The Ask flag's gate (DIAAT-547, D14, D15): no file in this repository switches ``hearing_assistant`` on.

The Ask routes and their refusal while the flag is off are ``recording/unit/api/test_ask_routes.py`` (DIAAT-531).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

_TRUE = r"(?:true|yes|on|1|y|t)"
# HEARING_ASSISTANT: true, HEARING_ASSISTANT=true, "HEARING_ASSISTANT": "true", - name: HEARING_ASSISTANT / value: "true",
# hearing_assistant: true (a values key), --set hearing_assistant=true, and a SQL insert of ('hearing_assistant', true).
_SETS_IT_ON = re.compile(
    rf"hearing_assistant[\"']?\s*[:=]\s*[\"']?{_TRUE}[\"']?(?![\w-])"
    rf"|hearing_assistant[\"']\s*,\s*[\"']?{_TRUE}[\"']?(?![\w-])"
    rf"|hearing_assistant[\"']?\s*\n\s*(?:-\s*)?value\s*:\s*[\"']?{_TRUE}[\"']?(?![\w-])",
    re.IGNORECASE,
)


def _deployment_files() -> list[Path]:
    files = [*REPO.glob("charts/**/*"), *REPO.glob("docker-compose*.y*ml"), *REPO.glob(".github/**/*")]
    files += [REPO / "run-local.sh", REPO / "Jenkinsfile_CNP", *REPO.glob(".env*"), *REPO.glob("alembic/versions/*.py")]
    return sorted(p for p in files if p.is_file() and p.stat().st_size < 2_000_000)


def test_the_scan_finds_the_files_it_must_scan():
    names = {p.name for p in _deployment_files()}
    assert {"values.yaml", "docker-compose.yml", "lint.yml", "run-local.sh"} <= names


def test_no_chart_compose_file_workflow_or_migration_switches_the_ask_flag_on():
    offenders = []
    for path in _deployment_files():
        text = path.read_text(errors="replace")
        if _SETS_IT_ON.search(text):
            offenders.append(str(path.relative_to(REPO)))
    assert offenders == [], (
        "hearing_assistant must stay off in every environment until the governance sign-off is recorded "
        "(D14, D15): remove it from " + ", ".join(offenders)
    )


@pytest.mark.parametrize(
    "text",
    [
        "HEARING_ASSISTANT: true",
        "HEARING_ASSISTANT=true",
        "HEARING_ASSISTANT: 'True'",
        '  HEARING_ASSISTANT: "true"',
        "hearing_assistant: yes",
        "--set api.env.HEARING_ASSISTANT=1",
        '- name: HEARING_ASSISTANT\n  value: "true"',
        "INSERT INTO system_feature_flag (name, value) VALUES ('hearing_assistant', true)",
    ],
)
def test_the_scan_pattern_catches_the_ways_a_file_could_switch_it_on(text):
    assert _SETS_IT_ON.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "HEARING_ASSISTANT: false",
        "HEARING_ASSISTANT=false",
        'HEARING_ASSISTANT: "false"',
        "HEARING_ASSISTANT:",
        "# HEARING_ASSISTANT must not be true",
        "HEARING_ASSISTANT_NOTE: true",
        "hearing_assistant: trueish",
    ],
)
def test_the_scan_pattern_leaves_alone_a_file_that_keeps_it_off(text):
    assert not _SETS_IT_ON.search(text)

"""The Ask governance gate (DIAAT-547, D14, D15; ask-5-governance-gate).

``docs/ask-governance-gate.md`` records the decisions that must be signed before the Ask feature answers anything.
This test cannot sign anything. It fails if the flag's default is switched on while the document still says the gate is
not signed, and if the document says signed while rows 1 to 4 are not.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from transcribe_api.runtime import settings_dictation

REPO = Path(__file__).resolve().parents[2]
GATE_FILE = REPO / "docs" / "ask-governance-gate.md"
FIRST_LINES = ("gate: not-signed-off", "gate: signed-off")
PLACEHOLDER = "TODO(owner)"
ROW = re.compile(r"^\|\s*(\d+)\.\s+(.*)$")


def first_line(text: str) -> str:
    return text.split("\n", 1)[0].strip()


def parse_rows(text: str) -> dict[int, dict[str, str]]:
    """Rows of the decisions table by number: the five cells Decision, Owner, Status, Date, Evidence."""
    rows: dict[int, dict[str, str]] = {}
    for line in text.splitlines():
        match = ROW.match(line.strip())
        if not match:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        assert len(cells) == 5, f"row {match.group(1)} has {len(cells)} cells, expected 5: {line!r}"
        number = int(match.group(1))
        assert number not in rows, f"row {number} appears twice"
        rows[number] = dict(zip(("decision", "owner", "status", "date", "evidence"), cells, strict=True))
    return rows


def row_is_signed(row: dict[str, str]) -> bool:
    """Signed means a named owner, the status 'Signed off', an ISO date and evidence: not a placeholder or empty."""
    empty = {"", "-", "none", "n/a", PLACEHOLDER.lower()}
    return (
        row["owner"].lower() not in empty
        and row["status"] == "Signed off"
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["date"]) is not None
        and row["evidence"].lower() not in empty
    )


def check_gate(text: str, flag_default_on: bool) -> list[str]:
    """What is wrong with the document, given the flag's default. An empty list means the gate holds."""
    problems: list[str] = []
    line = first_line(text)
    if line not in FIRST_LINES:
        problems.append(f"the first line must be one of {FIRST_LINES}, not {line!r}")
    rows = parse_rows(text)
    if sorted(rows) != list(range(1, 14)):
        problems.append(f"the table must have rows 1 to 13, found {sorted(rows)}")
    if flag_default_on and line != "gate: signed-off":
        problems.append("the flag hearing_assistant defaults to on but the first line is not 'gate: signed-off'")
    if line == "gate: signed-off":
        unsigned = [n for n in (1, 2, 3, 4) if n not in rows or not row_is_signed(rows[n])]
        if unsigned:
            problems.append(f"'gate: signed-off' but rows {unsigned} are not signed")
    return problems


def flag_defaults() -> dict[str, bool]:
    """The default of HEARING_ASSISTANT in the settings class and in each environment's subclass."""
    classes = (
        settings_dictation.Settings,
        settings_dictation.LocalSettings,
        settings_dictation.ProductionSettings,
    )
    return {cls.__name__: bool(cls.model_fields["HEARING_ASSISTANT"].default) for cls in classes}


# --- the real document ----------------------------------------------------------------------------------------------


def test_the_gate_file_exists_and_starts_with_its_status_line():
    assert GATE_FILE.is_file(), "docs/ask-governance-gate.md is named by the flag's description and must exist"
    assert first_line(GATE_FILE.read_text()) in FIRST_LINES


def test_the_table_has_thirteen_rows_in_order_with_five_cells_each():
    rows = parse_rows(GATE_FILE.read_text())
    assert list(rows) == list(range(1, 14))
    assert all(row["decision"] for row in rows.values())


def test_the_gate_is_not_signed_by_anyone_in_this_build():
    """Nobody has signed. Every Owner and Status cell is the placeholder; the first line says so."""
    text = GATE_FILE.read_text()
    assert first_line(text) == "gate: not-signed-off"
    for number, row in parse_rows(text).items():
        assert row["owner"] == PLACEHOLDER, f"row {number}: the owner is not a placeholder"
        assert row["status"] == PLACEHOLDER, f"row {number}: the status is not a placeholder"


def test_the_document_states_the_rule_and_the_synthetic_data_rule():
    text = GATE_FILE.read_text()
    assert "is not switched on for anyone with real hearings until rows 1 to 4 are signed" in text
    assert "synthetic hearings only" in text


def test_the_flag_defaults_to_off_while_the_gate_is_not_signed_off():
    """The guard: switching the default on needs the document to say 'gate: signed-off' in the same commit."""
    problems = check_gate(GATE_FILE.read_text(), flag_default_on=any(flag_defaults().values()))
    assert problems == [], "; ".join(problems)


def test_the_flag_default_is_read_from_every_settings_class():
    assert set(flag_defaults()) == {"Settings", "LocalSettings", "ProductionSettings"}


# --- the guard itself, on made-up documents ------------------------------------------------------------------------


def _doc(first: str, signed_rows: tuple[int, ...] = ()) -> str:
    lines = [first, "", "| Decision | Owner | Status | Date | Evidence |", "|---|---|---|---|---|"]
    for n in range(1, 14):
        if n in signed_rows:
            lines.append(f"| {n}. A decision | Some role | Signed off | 2027-01-31 | A document title |")
        else:
            lines.append(f"| {n}. A decision | {PLACEHOLDER} | {PLACEHOLDER} | - | None |")
    return "\n".join(lines) + "\n"


def test_guard_passes_a_not_signed_document_with_the_flag_off():
    assert check_gate(_doc("gate: not-signed-off"), flag_default_on=False) == []


def test_guard_fails_when_the_flag_defaults_on_and_the_gate_is_not_signed():
    problems = check_gate(_doc("gate: not-signed-off"), flag_default_on=True)
    assert len(problems) == 1 and "defaults to on" in problems[0]


def test_guard_fails_when_the_flag_defaults_on_and_the_first_line_is_missing_or_unknown():
    assert check_gate(_doc("# Ask governance"), flag_default_on=True) != []
    assert check_gate(_doc("gate: signed"), flag_default_on=False) != []


def test_guard_passes_a_signed_document_only_when_rows_one_to_four_are_signed():
    assert check_gate(_doc("gate: signed-off", (1, 2, 3, 4)), flag_default_on=True) == []
    problems = check_gate(_doc("gate: signed-off", (1, 2, 3)), flag_default_on=True)
    assert len(problems) == 1 and "[4]" in problems[0]


def test_guard_does_not_accept_a_signed_line_over_placeholder_rows():
    assert check_gate(_doc("gate: signed-off"), flag_default_on=True) != []


@pytest.mark.parametrize(
    "owner, status, date, evidence",
    [
        (PLACEHOLDER, "Signed off", "2027-01-31", "A document"),
        ("A role", PLACEHOLDER, "2027-01-31", "A document"),
        ("A role", "Signed off", "-", "A document"),
        ("A role", "Signed off", "31 January", "A document"),
        ("A role", "Signed off", "2027-01-31", "None"),
        ("A role", "Signed off", "2027-01-31", ""),
        ("A role", "In progress", "2027-01-31", "A document"),
    ],
)
def test_a_row_with_any_part_missing_is_not_signed(owner, status, date, evidence):
    row = {"decision": "x", "owner": owner, "status": status, "date": date, "evidence": evidence}
    assert row_is_signed(row) is False


def test_guard_fails_when_a_row_is_missing_or_repeated():
    text = _doc("gate: not-signed-off").replace("| 13. A decision", "| 12. A decision")
    with pytest.raises(AssertionError):
        check_gate(text, flag_default_on=False)
    missing = "\n".join(line for line in _doc("gate: not-signed-off").splitlines() if not line.startswith("| 13."))
    assert any("rows 1 to 13" in p for p in check_gate(missing, flag_default_on=False))

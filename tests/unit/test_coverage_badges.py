import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / ".github" / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


badges = _load("coverage_badges")
mutation_score = _load("mutation_score")


def _coverage(tmp_path: Path, covered: int, valid: int) -> Path:
    report = tmp_path / "coverage-unit.xml"
    report.write_text(
        f'<?xml version="1.0" ?>\n<coverage lines-valid="{valid}" lines-covered="{covered}"></coverage>\n'
    )
    return report


def _score(tmp_path: Path, score: float) -> Path:
    report = tmp_path / "mutation-score.json"
    report.write_text(json.dumps({"score": score}))
    return report


def test_rounds_unit_coverage_down(tmp_path):
    assert badges.badge("unit-coverage", _coverage(tmp_path, 8999, 10_000)).value == 89


@pytest.mark.parametrize(("covered", "colour"), [(8999, badges.AMBER), (9000, badges.GREEN), (9001, badges.GREEN)])
def test_colours_unit_coverage_green_from_90_percent_amber_below(tmp_path, covered, colour):
    assert badges.badge("unit-coverage", _coverage(tmp_path, covered, 10_000)).colour == colour


@pytest.mark.parametrize(
    ("score", "value", "colour"),
    [(69.99, 69, badges.AMBER), (70, 70, badges.GREEN), (70.01, 70, badges.GREEN)],
)
def test_rounds_the_mutation_score_down_and_colours_it_green_from_70_percent(tmp_path, score, value, colour):
    drawn = badges.badge("mutation-score", _score(tmp_path, score))

    assert (drawn.value, drawn.colour) == (value, colour)


def test_draws_the_label_and_the_figure_and_names_them_for_screen_readers(tmp_path):
    svg = badges.badge("unit-coverage", _coverage(tmp_path, 9312, 10_000)).svg

    assert ">unit coverage</text>" in svg
    assert ">93%</text>" in svg
    assert 'aria-label="unit coverage: 93%"' in svg
    assert f'fill="{badges.GREEN}"' in svg


def test_refuses_a_missing_report_rather_than_drawing_a_figure(tmp_path):
    with pytest.raises(FileNotFoundError, match="No report at"):
        badges.badge("unit-coverage", tmp_path / "coverage-unit.xml")


def test_refuses_a_report_without_the_figure(tmp_path):
    empty = tmp_path / "mutation-score.json"
    empty.write_text("{}")

    with pytest.raises(ValueError, match="no mutation score"):
        badges.badge("mutation-score", empty)
    with pytest.raises(ValueError, match="measured no lines"):
        badges.badge("unit-coverage", _coverage(tmp_path, 0, 0))


def _job(tmp_path: Path, name: str, counts: dict[str, int], all_mutants: int) -> Path:
    job = tmp_path / f"mutmut-{name}.json"
    job.write_text(json.dumps({"job": name, "counts": counts, "all_mutants": all_mutants}))
    return job


def test_combine_writes_the_score_the_badge_reads_even_below_the_floor(tmp_path):
    jobs = [
        _job(tmp_path, "api", {"killed": 6, "survived": 4}, 20),
        _job(tmp_path, "stt", {"killed": 7, "timeout": 1, "survived": 2}, 20),
    ]
    out = tmp_path / "mutation-score.json"

    assert mutation_score.combine(80, jobs, out) == 1
    assert json.loads(out.read_text()) == {"score": 70.0, "mutants": 20, "caught": 14}


def test_combine_writes_no_score_when_a_mutant_was_not_checked(tmp_path):
    jobs = [_job(tmp_path, "api", {"killed": 6, "not checked": 4}, 10)]
    out = tmp_path / "mutation-score.json"

    assert mutation_score.combine(50, jobs, out) == 1
    assert not out.exists()

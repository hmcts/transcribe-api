import importlib.util
import json
from collections.abc import Iterable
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


@pytest.fixture(autouse=True)
def _no_job_summary(monkeypatch):
    """CI sets GITHUB_STEP_SUMMARY for pytest too: these tests must not write to the job's summary."""
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def _coverage(tmp_path: Path, covered: int, valid: int, branches: tuple[int, int] = (0, 0)) -> Path:
    """A report as coverage.py writes it, with the rate rounded to four figures."""
    report = tmp_path / "coverage-unit.xml"
    rate = f"{covered / valid:.4g}" if valid else "1"
    report.write_text(
        f'<?xml version="1.0" ?>\n<coverage lines-valid="{valid}" lines-covered="{covered}" line-rate="{rate}"'
        f' branches-valid="{branches[1]}" branches-covered="{branches[0]}"></coverage>\n'
    )
    return report


def _draw(tmp_path: Path, report: Path, *flags: str) -> int:
    return badges.main([*flags, "unit-coverage", str(report), str(tmp_path / "unit-coverage.svg")])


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


def test_fails_at_89_995_percent_of_lines_which_the_reports_rounded_line_rate_reads_as_90(tmp_path):
    assert _draw(tmp_path, _coverage(tmp_path, 14_707, 16_342), "--fail-below-target") == 1
    assert ">89%</text>" in (tmp_path / "unit-coverage.svg").read_text()


def test_passes_at_exactly_90_percent_of_lines(tmp_path):
    assert _draw(tmp_path, _coverage(tmp_path, 9_000, 10_000), "--fail-below-target") == 0
    assert ">90%</text>" in (tmp_path / "unit-coverage.svg").read_text()


def test_draws_an_amber_badge_without_failing_unless_asked(tmp_path):
    assert _draw(tmp_path, _coverage(tmp_path, 14_707, 16_342)) == 0


def test_writes_lines_and_branches_rounded_down_to_the_job_summary(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    _draw(tmp_path, _coverage(tmp_path, 14_707, 16_342, branches=(3_082, 3_696)))

    assert summary.read_text() == (
        "unit coverage: 89% (target 90%): lines 89.99% (14,707 of 16,342), branches 83.38% (3,082 of 3,696)\n"
    )


API, STT = "transcribe_api.api.x_upload__mutmut_1", "transcribe_api.stt.x_poll__mutmut_1"


def _job(tmp_path: Path, name: str, statuses: dict[str, str], all_mutants: Iterable[str]) -> Path:
    job = tmp_path / f"mutmut-{name}.json"
    job.write_text(json.dumps({"job": name, "all_mutants": sorted(all_mutants), "statuses": statuses}))
    return job


def _mutants(module: str, counts: dict[str, int]) -> dict[str, str]:
    statuses = [status for status, number in counts.items() for _ in range(number)]
    return {f"{module}.x_f__mutmut_{n}": status for n, status in enumerate(statuses, start=1)}


def _problems(capsys) -> list[str]:
    return [line.removeprefix("- ") for line in capsys.readouterr().out.splitlines() if line.startswith("- ")]


def test_combine_writes_the_score_the_badge_reads_even_below_the_floor(tmp_path):
    api = _mutants("transcribe_api.api", {"killed": 6, "survived": 4})
    stt = _mutants("transcribe_api.stt", {"killed": 7, "timeout": 1, "survived": 2})
    jobs = [_job(tmp_path, "api", api, api | stt), _job(tmp_path, "stt", stt, api | stt)]
    out = tmp_path / "mutation-score.json"

    assert mutation_score.combine(80, jobs, out) == 1
    assert json.loads(out.read_text()) == {"score": 70.0, "mutants": 20, "caught": 14}


def test_combine_writes_no_score_when_a_mutant_was_not_checked(tmp_path):
    api = _mutants("transcribe_api.api", {"killed": 6, "not checked": 4})
    out = tmp_path / "mutation-score.json"

    assert mutation_score.combine(50, [_job(tmp_path, "api", api, api)], out) == 1
    assert not out.exists()


@pytest.mark.parametrize(
    ("one", "two", "problems"),
    [
        pytest.param(
            [API],
            [API],
            [
                "mutants in more than one job: 1 in `transcribe_api.api` (one, two); give each module only one job",
                "mutants in no job: 1 in `transcribe_api.stt`; give each module a job",
            ],
            id="in-two-jobs-hiding-one-in-none",
        ),
        pytest.param(
            [API, STT],
            [STT],
            ["mutants in more than one job: 1 in `transcribe_api.stt` (one, two); give each module only one job"],
            id="in-two-jobs",
        ),
        pytest.param([API], [], ["mutants in no job: 1 in `transcribe_api.stt`; give each module a job"], id="in-none"),
    ],
)
def test_combine_names_the_modules_of_mutants_not_in_exactly_one_job_and_writes_no_score(
    tmp_path, capsys, one, two, problems
):
    jobs = [
        _job(tmp_path, "one", dict.fromkeys(one, "killed"), [API, STT]),
        _job(tmp_path, "two", dict.fromkeys(two, "killed"), [API, STT]),
    ]
    out = tmp_path / "mutation-score.json"

    assert mutation_score.combine(0, jobs, out) == 1
    assert _problems(capsys) == problems
    assert not out.exists()


def test_combine_writes_no_score_when_the_jobs_saw_different_mutants(tmp_path, capsys):
    jobs = [_job(tmp_path, "one", {API: "killed"}, [API, STT]), _job(tmp_path, "two", {STT: "killed"}, [STT])]
    out = tmp_path / "mutation-score.json"

    assert mutation_score.combine(0, jobs, out) == 1
    assert _problems(capsys) == ["the jobs did not see the same mutants: one saw 2, two saw 1"]
    assert not out.exists()


def test_combine_writes_no_score_when_a_job_counts_a_mutant_mutmut_did_not_generate(tmp_path, capsys):
    out = tmp_path / "mutation-score.json"

    assert mutation_score.combine(0, [_job(tmp_path, "one", {API: "killed", STT: "killed"}, [API])], out) == 1
    assert _problems(capsys) == ["mutants that mutmut did not generate: 1 in `transcribe_api.stt` (one)"]
    assert not out.exists()

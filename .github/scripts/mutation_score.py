"""Mutation score for the nightly mutmut jobs (DIAAT-409).

`count` writes one job's share of `mutmut results --all true` as JSON. `combine`
adds the jobs up, and fails below the floor, if a mutant was left unchecked, or if
the jobs did not cover every mutant exactly once.
"""

import argparse
import fnmatch
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

CAUGHT = ("killed", "timeout")
NOT_CAUGHT = ("survived", "no tests", "suspicious", "segfault")


def mutant_statuses() -> dict[str, str]:
    listing = subprocess.run(["mutmut", "results", "--all", "true"], capture_output=True, text=True, check=True).stdout
    statuses = {}
    for line in listing.splitlines():
        name, separator, status = line.strip().rpartition(": ")
        if separator:
            statuses[name] = status
    return statuses


def count(job: str, patterns: list[str], out: Path) -> None:
    statuses = mutant_statuses()
    mine = {name: status for name, status in statuses.items() if any(fnmatch.fnmatchcase(name, p) for p in patterns)}
    out.write_text(
        json.dumps(
            {
                "job": job,
                "all_mutants": len(statuses),
                "counts": Counter(mine.values()),
                "not_caught": sorted(name for name, status in mine.items() if status in NOT_CAUGHT),
            },
            indent=2,
        )
    )
    caught, tested, score = _score(Counter(mine.values()))
    print(f"{job}: {caught} of {tested} mutants caught ({score:.1f}%)")


def _score(counts: Counter) -> tuple[int, int, float]:
    tested = sum(counts.values()) - counts["skipped"]
    caught = sum(counts[status] for status in CAUGHT)
    return caught, tested, 100 * caught / tested if tested else 0.0


def combine(floor: float, files: list[Path], out: Path | None = None) -> int:
    jobs = [json.loads(file.read_text()) for file in files]
    total: Counter = Counter()
    rows = [
        "| Job | Mutants | Caught | Survived | No test | Not checked | Score |",
        "|---|---|---|---|---|---|---|",
    ]
    for job in jobs:
        counts = Counter(job["counts"])
        total.update(counts)
        caught, _, score = _score(counts)
        rows.append(
            f"| {job['job']} | {sum(counts.values())} | {caught} | {counts['survived']} "
            f"| {counts['no tests']} | {counts['not checked']} | {score:.1f}% |"
        )
    caught, _, score = _score(total)
    rows.append(
        f"| **All** | {sum(total.values())} | {caught} | {total['survived']} "
        f"| {total['no tests']} | {total['not checked']} | **{score:.1f}%** |"
    )

    problems = []
    seen = {job["all_mutants"] for job in jobs}
    covered_once = len(seen) == 1 and sum(total.values()) == seen.pop()
    if not covered_once:
        problems.append("the jobs did not cover every mutant exactly once: give each module a job")
    if total["not checked"]:
        problems.append(f"{total['not checked']} mutants were not checked")
    if score < floor:
        problems.append(f"the score, {score:.1f}%, is below the floor of {floor:g}%")

    summary = "\n".join([*rows, "", f"The floor is {floor:g}%.", *(f"- {problem}" for problem in problems)])
    print(summary)
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(step_summary, "a") as file:
            file.write(summary + "\n")
    # For the badge (coverage_badges.py): only a score over every mutant.
    if out and covered_once and not total["not checked"]:
        out.write_text(json.dumps({"score": score, "mutants": sum(total.values()), "caught": caught}, indent=2) + "\n")
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    count_parser = commands.add_parser("count")
    count_parser.add_argument("job")
    count_parser.add_argument("patterns", nargs="+")
    count_parser.add_argument("--out", type=Path, required=True)
    combine_parser = commands.add_parser("combine")
    combine_parser.add_argument("--floor", type=float, required=True)
    combine_parser.add_argument("files", nargs="+", type=Path)
    combine_parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.command == "count":
        count(args.job, args.patterns, args.out)
        return 0
    return combine(args.floor, args.files, args.out)


if __name__ == "__main__":
    sys.exit(main())

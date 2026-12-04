"""The README's badges (DIAAT-409): unit coverage and the mutation score.

Whole percentages, rounded down, so "90%" always means the target is met: green at
or above it, amber below. `unit-coverage` reads coverage.py's XML report (lines),
`mutation-score` the file `mutation_score.py combine --out` writes.

With `--fail-below-target` it also fails when the badge is amber: the Postgres tests
job's 90% gate, so the gate and the badge cannot disagree. Both use the line counts;
the report's `line-rate` is rounded to four figures, so it reads 89.995% as 90%.
"""

import argparse
import json
import math
import os
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

GREEN = "#00703c"
AMBER = "#b45309"
LABEL_GREY = "#505a5f"


def unit_coverage(report: Path) -> float:
    root = ET.parse(report).getroot()
    valid = int(root.get("lines-valid", "0"))
    if not valid:
        raise ValueError("The coverage report measured no lines")
    return 100 * int(root.get("lines-covered", "0")) / valid


def mutation_score(report: Path) -> float:
    try:
        return float(json.loads(report.read_text())["score"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("The report gives no mutation score") from error


def unit_coverage_counts(report: Path) -> str:
    root = ET.parse(report).getroot()
    measured = []
    for measure in ("lines", "branches"):
        if valid := int(root.get(f"{measure}-valid", "0")):
            covered = int(root.get(f"{measure}-covered", "0"))
            hundredths = 10_000 * covered // valid
            measured.append(f"{measure} {hundredths // 100}.{hundredths % 100:02d}% ({covered:,} of {valid:,})")
    return ", ".join(measured)


BADGES: dict[str, tuple[str, int, Callable[[Path], float]]] = {
    "unit-coverage": ("unit coverage", 90, unit_coverage),
    "mutation-score": ("mutation score", 70, mutation_score),
}
SUMMARY_DETAILS: dict[str, Callable[[Path], str]] = {"unit-coverage": unit_coverage_counts}


# Verdana's advance widths at 11px. textLength then fits the text to its box in
# whichever font the viewer has.
_WIDTHS = {
    " ": 3.9, "%": 11.7, "a": 6.6, "b": 6.9, "c": 5.7, "d": 6.9, "e": 6.6, "f": 3.9, "g": 6.9,
    "h": 7, "i": 3, "j": 3.8, "k": 6.5, "l": 3, "m": 10.7, "n": 7, "o": 6.7, "p": 6.9, "q": 6.9,
    "r": 4.7, "s": 5.7, "t": 4.3, "u": 7, "v": 6.5, "w": 9, "x": 6.5, "y": 6.5, "z": 5.8,
}  # fmt: skip


def _box_width(text: str) -> int:
    return math.floor(sum(_WIDTHS.get(character, 7) for character in text) + 0.5) + 10


@dataclass(frozen=True)
class Badge:
    label: str
    value: int
    target: int
    colour: str

    @property
    def svg(self) -> str:
        value = f"{self.value}%"
        label_width, value_width = _box_width(self.label), _box_width(value)
        width = label_width + value_width
        return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="20" role="img" aria-label="{self.label}: {value}">
  <title>{self.label}: {value}</title>
  <clipPath id="round"><rect width="{width}" height="20" rx="3"/></clipPath>
  <g clip-path="url(#round)">
    <rect width="{label_width}" height="20" fill="{LABEL_GREY}"/>
    <rect x="{label_width}" width="{value_width}" height="20" fill="{self.colour}"/>
  </g>
  <g fill="#fff" font-family="Verdana,DejaVu Sans,sans-serif" font-size="11" text-anchor="middle">
    <text x="{label_width / 2:g}" y="14" textLength="{label_width - 10}">{self.label}</text>
    <text x="{label_width + value_width / 2:g}" y="14" textLength="{value_width - 10}">{value}</text>
  </g>
</svg>
"""


def badge(kind: str, report: Path) -> Badge:
    if not report.exists():
        raise FileNotFoundError(f"No report at {report}")
    label, target, figure = BADGES[kind]
    value = math.floor(figure(report))
    return Badge(label, value, target, GREEN if value >= target else AMBER)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=BADGES)
    parser.add_argument("report", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--fail-below-target", action="store_true")
    args = parser.parse_args(argv)
    try:
        drawn = badge(args.kind, args.report)
    except (OSError, ValueError, ET.ParseError) as error:
        print(error, file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(drawn.svg)
    line = f"{drawn.label}: {drawn.value}% (target {drawn.target}%)"
    if counts := SUMMARY_DETAILS.get(args.kind):
        line += f": {counts(args.report)}"
    print(line)
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(step_summary, "a") as file:
            file.write(line + "\n")
    if args.fail_below_target and drawn.value < drawn.target:
        print(f"{drawn.label} is below {drawn.target}%", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

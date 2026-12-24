"""DIAAT-547 backend-19 spike (D6, D31): the numbered-prefix detector for repeating parties.

SPIKE ONLY. Not product code and not imported from ``src/``. It lives under ``tests/unit`` beside
``template_docx.py`` so its tests can build Word templates with that module's fixtures. The web owner of
workspace-19 (DIAAT-559) ports ``numbered_prefix_groups`` to ``lib/workspace/repeat-groups.ts``; this
file is the reference for what it should do and where it gives up.

D6: Phase 2 keeps the template's numbered boxes (``Party1Name``, ``Party1Title``, ``Party1Rep``,
``Party2Name``...) and the judge's form shows them as a repeater (two parties, "Add another party").
The detector reads only the template's field tags. It is a heuristic: a template whose tags do not
follow the pattern is not grouped, and its boxes show one by one, as today.

The pattern, exactly:

* A tag is ``<prefix><n><suffix>``: ``n`` is the FIRST run of digits in the tag (a run of one or two
  digits with no leading zero, so 1 to 99; a longer run or a leading zero is not a number), ``prefix`` is what comes before it (it must not be empty) and ``suffix``
  what comes after (it may be empty). ``Party1Name`` is prefix ``Party``, n 1, suffix ``Name``.
  ``Party_1_Name`` is prefix ``Party_``, n 1, suffix ``_Name``: a separator belongs to the prefix or
  the suffix, so ``Party1Name`` and ``Party_1_Name`` are never mixed in one group.
* Tags with the same prefix are one candidate group. It is returned only if
    1. its numbers are exactly 1, 2, ... k with k at least ``min_instances`` (default 2),
    2. every number has the same set of suffixes (every party has a name, a title and a
       representative; a Party 2 with a box Party 1 lacks is not a repeat), and
    3. each instance has at least ``min_fields`` boxes (default 2: a numbered list of single lines
       such as ``Address1``, ``Address2`` is not a repeating party).
* The result is ``[(prefix, [tags])]``: groups in the order of their first tag in the input, each with
  its tags by number and, within a number, in input order. Duplicates in the input are dropped.
"""

from __future__ import annotations

import re


def split_numbered(tag: str) -> tuple[str, int, str] | None:
    """``(prefix, n, suffix)`` for a tag with a number in it, else None.

    ``n`` is the first run of digits: one or two of them, no leading zero. A run of three or more
    digits (``Form100``), or one with a leading zero (``Party01``), is not a number here.
    """
    match = re.search(r"[0-9]+", tag)
    if match is None or match.start() == 0:
        return None
    digits = match.group()
    if len(digits) > 2 or digits.startswith("0"):
        return None
    return tag[: match.start()], int(digits), tag[match.end() :]


def numbered_prefix_groups(
    tags: list[str], *, min_instances: int = 2, min_fields: int = 2
) -> list[tuple[str, list[str]]]:
    """The groups of tags that repeat over a numbered prefix, as the module docstring says."""
    unique = list(dict.fromkeys(tags))
    candidates: dict[str, dict[int, list[tuple[str, str]]]] = {}
    for tag in unique:
        parts = split_numbered(tag)
        if parts is None:
            continue
        prefix, n, suffix = parts
        candidates.setdefault(prefix, {}).setdefault(n, []).append((suffix, tag))
    groups: list[tuple[str, list[str]]] = []
    for prefix, instances in candidates.items():
        numbers = sorted(instances)
        if numbers != list(range(1, len(numbers) + 1)) or len(numbers) < min_instances:
            continue
        suffix_sets = [sorted(s for s, _ in instances[n]) for n in numbers]
        if any(s != suffix_sets[0] for s in suffix_sets):
            continue
        if len(suffix_sets[0]) < min_fields or len(set(suffix_sets[0])) != len(suffix_sets[0]):
            continue
        groups.append((prefix, [tag for n in numbers for _, tag in instances[n]]))
    order = {tag: i for i, tag in enumerate(unique)}
    return sorted(groups, key=lambda group: min(order[tag] for tag in group[1]))

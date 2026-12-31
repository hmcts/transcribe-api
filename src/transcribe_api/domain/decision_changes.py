"""What changed between two versions of a decision, in plain words (DIAAT-543 AC 5.1.2, DIAAT-562, DA-12).

``summary_lines(previous_snapshot, new_snapshot)`` compares two version snapshots (``domain/decisions._snapshot``) and
answers the lines the Versions list shows, such as ``Edited “Background”`` or ``Answered “Legal issues”: Asylum Post-NABA``.
It is a pure function: no database, no clock.

**What a line may hold.** The label of a box (the template's own words), the name of a template, a number of words, and
the answer to a *choice* (a Choose one, Choose several or Yes/No question: the options are the template's, as the
prototype's “Legal issues” line shows them; one the judge typed under "Other" is "an answer of your own"). It never holds what the judge wrote: not an edited paragraph, not a typed or
free-text answer, not a dictated word (an answer to a free-text question is "Answered “Case reference”", nothing more).

The lines, in the order of the template's boxes after the template line:

* ``Changed template: <old name> to <new name>`` (the same name with another version number:
  ``Changed template: version 3 to version 4 of “<name>”``, else just ``Changed template``);
* ``Answered “<label>”``, ``Changed the answer to “<label>”`` and ``Cleared the answer to “<label>”`` (a choice adds
  ``: <the choice>``, except when cleared);
* ``Dictated “<label>” (<n> words)`` and ``Cleared the dictation for “<label>”``;
* ``Edited “<label>”`` (the box's edit is new or its words changed) and ``Reset “<label>”`` (its edit was removed).

The quote and status lines belong to the units that make those events (``decision-8`` for a quote, ``set_status`` for a
status): they write their own line, so none is made here. A snapshot written before a key existed (``dictation``,
``choices``) simply gives no line of that kind: nothing is guessed.

The order of the blocks in a stored snapshot is the order of the *new* snapshot passed in (a database's JSON type does not
keep key order), so call this with the snapshot just built, not one read back.
"""

from __future__ import annotations

from typing import Any

ANSWERED = "Answered “{label}”"
CHANGED_ANSWER = "Changed the answer to “{label}”"
CLEARED_ANSWER = "Cleared the answer to “{label}”"
DICTATED = "Dictated “{label}” ({words})"
CLEARED_DICTATION = "Cleared the dictation for “{label}”"
EDITED = "Edited “{label}”"
RESET = "Reset “{label}”"
CHANGED_TEMPLATE = "Changed template"


def edited_line(label: str) -> str:
    return EDITED.format(label=label)


def reset_line(label: str) -> str:
    return RESET.format(label=label)


def _words(count: int) -> str:
    return f"{count} word" if count == 1 else f"{count} words"


def _answer(value: Any) -> Any:
    """An answer as it is compared: nothing (``None``) for no answer, else the trimmed text, the list of trimmed
    non-empty texts, or the yes or no."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        items = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return items or None
    return None


def _blocks(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    document = snapshot.get("document")
    blocks = document.get("blocks") if isinstance(document, dict) else None
    return blocks if isinstance(blocks, dict) else {}


def _template_line(previous: dict[str, Any], new: dict[str, Any]) -> str | None:
    before, after = previous.get("template"), new.get("template")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    # The id too: two templates made from the same file with the same fields have the same revision.
    if (before.get("id"), before.get("revision")) == (after.get("id"), after.get("revision")):
        return None
    info_before = (previous.get("document") or {}).get("template") or {}
    info_after = (new.get("document") or {}).get("template") or {}
    old_name, new_name = info_before.get("name"), info_after.get("name")
    if old_name and new_name and old_name != new_name:
        return f"{CHANGED_TEMPLATE}: {old_name} to {new_name}"
    old_number, new_number = info_before.get("version_number"), info_after.get("version_number")
    if new_name and old_number is not None and new_number is not None and old_number != new_number:
        return f"{CHANGED_TEMPLATE}: version {old_number} to version {new_number} of “{new_name}”"
    return CHANGED_TEMPLATE


def _edit_texts(snapshot: dict[str, Any], tag: str) -> list[str] | None:
    """The words of a box's edit in a snapshot, or None when the box has none."""
    edit = (snapshot.get("edits") or {}).get(tag)
    paragraphs = edit.get("paragraphs") if isinstance(edit, dict) else None
    if not isinstance(paragraphs, list):
        return None
    return [p.get("text", "") for p in paragraphs if isinstance(p, dict)]


def _answer_line(tag: str, label: str, previous: dict[str, Any], new: dict[str, Any]) -> str | None:
    before = _answer((previous.get("answers") or {}).get(tag))
    after = _answer((new.get("answers") or {}).get(tag))
    if before == after:
        return None
    if after is None:
        return CLEARED_ANSWER.format(label=label)
    line = (ANSWERED if before is None else CHANGED_ANSWER).format(label=label)
    choice = (new.get("choices") or {}).get(tag)
    return f"{line}: {choice}" if isinstance(choice, str) and choice else line


def _dictation_line(tag: str, label: str, previous: dict[str, Any], new: dict[str, Any]) -> str | None:
    if "dictation" not in previous or "dictation" not in new:
        return None
    before, after = previous["dictation"].get(tag) or {}, new["dictation"].get(tag) or {}
    if before.get("sha256") == after.get("sha256"):
        return None
    words = int(after.get("words") or 0)
    if words == 0:
        return CLEARED_DICTATION.format(label=label)
    return DICTATED.format(label=label, words=_words(words))


def _edit_line(tag: str, label: str, previous: dict[str, Any], new: dict[str, Any]) -> str | None:
    if "edits" not in previous or "edits" not in new:
        return None
    before, after = _edit_texts(previous, tag), _edit_texts(new, tag)
    if after is not None and after != before:
        return edited_line(label)
    if after is None and before is not None:
        return reset_line(label)
    return None


def summary_lines(previous_snapshot: dict[str, Any] | None, new_snapshot: dict[str, Any]) -> list[str]:
    """The plain-words lines for what changed from ``previous_snapshot`` to ``new_snapshot`` (no previous: none). See the
    module's text for each line. Never raises on a snapshot of an older shape; it gives the lines it can."""
    return [line for _tag, line in summary_entries(previous_snapshot, new_snapshot)]


def summary_entries(
    previous_snapshot: dict[str, Any] | None, new_snapshot: dict[str, Any]
) -> list[tuple[str | None, str]]:
    """``summary_lines`` with the tag of the box each line is about (``None`` for the template's line): two boxes may share
    a label, and so a line, and a rule about one box must not reach the other."""
    if not previous_snapshot:
        return []
    lines: list[tuple[str | None, str]] = []
    if (line := _template_line(previous_snapshot, new_snapshot)) is not None:
        lines.append((None, line))
    new_blocks, old_blocks = _blocks(new_snapshot), _blocks(previous_snapshot)
    for tag in [*new_blocks, *(t for t in old_blocks if t not in new_blocks)]:
        block = new_blocks.get(tag) or old_blocks[tag]
        label = block.get("label") or tag
        kind = block.get("kind")
        if kind == "question":
            line = _answer_line(tag, label, previous_snapshot, new_snapshot)
            if line is not None:
                lines.append((tag, line))
        if kind == "dictated":
            line = _dictation_line(tag, label, previous_snapshot, new_snapshot)
            if line is not None:
                lines.append((tag, line))
        line = _edit_line(tag, label, previous_snapshot, new_snapshot)
        if line is not None:
            lines.append((tag, line))
    return lines

"""A jurisdiction's content lists: wording its Legal Text Manager keeps for templates.

A content list ("Hearing types", "Documents considered"...) belongs to one jurisdiction
and is never shared. It has parts, each with a name, a tag and a kind (short text, long
text or lines), and items: a title the judge chooses by, and a value for each part. A
template asks the judge to choose one or several items of a list, and its boxes print a
part of the items chosen (documents/uploaded_templates.py). New lists and parts are
content, not code: they need no release.

Lists are kept with the jurisdiction's legal wording (``document_content.content``,
under ``lists``). None is built in: a jurisdiction has the lists its Legal Text Manager
made, and no others. The legal frameworks, hearing types and anonymity text kept apart
before content lists were made lists like any other by migration 0021.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

PartKind = Literal["short_text", "long_text", "lines"]
PART_KINDS: tuple[PartKind, ...] = ("short_text", "long_text", "lines")

# What a box prints of a list when it prints an item's title rather than a part.
TITLE = "title"

# The id migration 0021 gave a jurisdiction's legal frameworks as a list, which the
# templates saved before content lists still name (uploaded_templates.modernise).
LEGAL_FRAMEWORKS = "legal_frameworks"

MAX_LISTS = 50
MAX_PARTS = 20
MAX_ITEMS = 500
MAX_NAME_LENGTH = 200
MAX_SHORT_TEXT = 2000
MAX_LONG_TEXT = 200_000
MAX_LINES = 200

# How the anonymity text kept before content lists said "nothing here": printed from a
# list, it is an empty part.
_DELETE = "[DELETE]"


@dataclass(frozen=True)
class Part:
    id: str
    name: str
    # The Word box tag it is printed in when a template's box is named after it.
    tag: str
    kind: PartKind


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    # Part id -> its text (short and long text) or its lines.
    values: dict[str, str | list[str]] = field(default_factory=dict)
    # No longer offered to judges; drafts that chose it still make their document.
    retired: bool = False

    def value(self, part: str) -> str | list[str]:
        if part == TITLE:
            return self.title
        found = self.values.get(part, "")
        if isinstance(found, str) and found.strip() == _DELETE:
            return ""
        return found


@dataclass(frozen=True)
class ContentList:
    id: str
    name: str
    parts: tuple[Part, ...]
    items: tuple[Item, ...]

    def part(self, part_id: str) -> Part | None:
        return next((p for p in self.parts if p.id == part_id), None)

    def item(self, item_id: str) -> Item | None:
        return next((i for i in self.items if i.id == item_id), None)

    @property
    def offered(self) -> list[Item]:
        """The items a judge can choose: not retired, in the list's order."""
        return [i for i in self.items if not i.retired]

    def kind_of(self, part_id: str) -> PartKind | None:
        """What ``part_id`` holds: an item's title is a short text."""
        if part_id == TITLE:
            return "short_text"
        part = self.part(part_id)
        return part.kind if part else None


# The jurisdiction's lists, as stored --------------------------------------------------


def _own(raw: dict[str, Any]) -> ContentList | None:
    """A stored list, or None for one this release cannot read (left as it is)."""
    try:
        parts = tuple(
            Part(id=str(p["id"]), name=str(p["name"]), tag=str(p["tag"]), kind=p["kind"])
            for p in raw.get("parts") or []
            if p.get("kind") in PART_KINDS
        )
        items = tuple(
            Item(
                id=str(i["id"]),
                title=str(i["title"]),
                values={str(k): v for k, v in (i.get("values") or {}).items()},
                retired=bool(i.get("retired")),
            )
            for i in raw.get("items") or []
        )
        return ContentList(id=str(raw["id"]), name=str(raw["name"]), parts=parts, items=items)
    except (KeyError, TypeError, AttributeError):
        return None


# The wording kept apart before content lists, as migration 0021 made it lists: each key's
# list name and its parts as (id, name, Word tag, kind), the part id being the key the
# wording had it under. Fixed here as 0021 fixed them, apart from the migration itself.
_KEPT_APART: dict[str, tuple[str, tuple[tuple[str, str, str, PartKind], ...]]] = {
    LEGAL_FRAMEWORKS: (
        "Legal frameworks",
        (("content", "Content", "LegalFramework", "long_text"), ("issues", "Issues", "Issues", "lines")),
    ),
    "hearing_types": (
        "Hearing types",
        (
            ("hearing_title", "Hearing title", "HearingTitle", "short_text"),
            ("hearing_description", "Description", "HearingDescription", "long_text"),
        ),
    ),
    "anonymity": (
        "Anonymity",
        (
            ("header", "Header", "AnonymityHead", "short_text"),
            ("identifier", "Identifier", "AnonymityOrder", "short_text"),
            ("content", "Content", "AnonymityReasonsText", "long_text"),
            ("order_header", "Order header", "AnonymityReasonsHeading", "short_text"),
            ("order_text", "Order text", "AnonymityOrderText", "long_text"),
        ),
    ),
}


def _kept_apart_rows(content: dict[str, Any], key: str) -> list[dict[str, Any]]:
    found = content.get(key)
    if key == "anonymity":
        found = found.get("statuses") if isinstance(found, dict) else None
    rows = [row for row in found or [] if isinstance(row, dict) and row.get("id")]
    if key == LEGAL_FRAMEWORKS:
        rows.sort(key=lambda row: row.get("rank") or 0)
    return rows


def with_wording_kept_apart(content: dict[str, Any]) -> dict[str, Any]:
    """``content`` with any wording kept apart (``legal_frameworks``, ``hearing_types``,
    ``anonymity``) moved into its lists, as migration 0021 moves it.

    During a rolling deployment an instance of the previous release can still save wording
    that way after 0021 has run. Read through this, nothing it saved is lost: an item the
    list has not got yet is added to it (the list made if there is none), and the next save
    writes the lists alone. ``content`` itself is not changed."""
    if not any(key in content for key in _KEPT_APART):
        return content
    lists = [dict(raw) for raw in content.get("lists") or [] if isinstance(raw, dict)]
    names = {str(raw.get("name", "")).casefold() for raw in lists}
    for key, (name, parts) in _KEPT_APART.items():
        rows = _kept_apart_rows(content, key)
        if not rows:
            continue
        target = next((raw for raw in lists if raw.get("id") == key), None)
        if target is None:
            if name.casefold() in names:  # a list of the jurisdiction's own has the name
                name = f"{name} (kept before content lists)"
            names.add(name.casefold())
            target = {
                "id": key,
                "name": name,
                "parts": [{"id": pid, "name": n, "tag": tag, "kind": kind} for pid, n, tag, kind in parts],
                "items": [],
            }
            lists.append(target)
        kinds = {part.get("id"): part.get("kind") for part in target.get("parts") or []}
        have = {item.get("id") for item in target.get("items") or []}
        added = [
            {
                "id": str(row["id"]),
                "title": str(row.get("title") or row["id"]),
                "values": {pid: _fitted(row.get(pid), kinds[pid]) for pid in kinds if pid in row},
                "retired": False,
            }
            for row in rows
            if str(row["id"]) not in have
        ]
        target["items"] = [*(target.get("items") or []), *added]
    moved = {key: value for key, value in content.items() if key not in _KEPT_APART}
    moved["lists"] = lists
    return moved


def content_lists(content: dict[str, Any]) -> list[ContentList]:
    """The jurisdiction's lists, in their order."""
    own = [_own(raw) for raw in content.get("lists") or [] if isinstance(raw, dict)]
    return [o for o in own if o is not None]


def by_id(lists: list[ContentList]) -> dict[str, ContentList]:
    return {lst.id: lst for lst in lists}


def tag_of(name: str) -> str:
    """A part's Word tag from its name: "Hearing title" is HearingTitle."""
    words = re.findall(r"[A-Za-z0-9]+", name)
    tag = "".join(w[:1].upper() + w[1:] for w in words)
    if tag[:1].isdigit():
        tag = f"Part{tag}"
    return tag[:MAX_NAME_LENGTH] or "Part"


def tag_key(tag: str) -> str:
    """How tags are matched: letters and digits only, any case."""
    return re.sub(r"[^a-z0-9]", "", tag.lower())


# Writing a jurisdiction's lists ----------------------------------------------------------


class PartWrite(BaseModel):
    """A part as the Legal Text Manager sets it: a new one has no id yet."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    # Left empty: made from its name.
    tag: str = Field(default="", max_length=MAX_NAME_LENGTH)
    kind: PartKind


class ListWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    parts: list[PartWrite] = Field(default_factory=list, max_length=MAX_PARTS)


class ItemWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    # Part id -> its value: text for short and long text, a list of lines for lines.
    values: dict[str, str | list[str]] = Field(default_factory=dict, max_length=MAX_PARTS)
    retired: bool = False

    @field_validator("values")
    @classmethod
    def _trimmed(cls, values: dict[str, str | list[str]]) -> dict[str, str | list[str]]:
        return {
            key: [line.strip() for line in value if line.strip()] if isinstance(value, list) else value.strip()
            for key, value in values.items()
        }


class ListError(ValueError):
    """A change to a list cannot be made; the message says why, in plain words."""


class ListNotFoundError(ListError):
    pass


class ListInUseError(ListError):
    """A part, list or item cannot go while templates or drafts use it."""


def _stored_lists(content: dict[str, Any]) -> list[dict[str, Any]]:
    lists = content.get("lists")
    if not isinstance(lists, list):
        lists = []
        content["lists"] = lists
    return lists


def _stored_list(content: dict[str, Any], list_id: str) -> dict[str, Any]:
    for raw in _stored_lists(content):
        if isinstance(raw, dict) and raw.get("id") == list_id:
            return raw
    msg = "No such list in this jurisdiction."
    raise ListNotFoundError(msg)


def _check_name(content: dict[str, Any], name: str, *, other_than: str | None = None) -> None:
    """A list's name is its own in the jurisdiction."""
    taken = {
        str(raw.get("name", "")).casefold()
        for raw in _stored_lists(content)
        if isinstance(raw, dict) and raw.get("id") != other_than
    }
    if name.casefold() in taken:
        msg = f"There is already a list called “{name}”."
        raise ListError(msg)


def _parts(written: list[PartWrite], existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    known = {p.get("id") for p in existing}
    parts: list[dict[str, Any]] = []
    sent = [part.id for part in written if part.id is not None]
    if len(sent) != len(set(sent)):
        msg = "A part is in the list twice: reload the list."
        raise ListError(msg)
    for part in written:
        if part.id is not None and part.id not in known:
            msg = f"The part “{part.name}” is not one of this list's."
            raise ListError(msg)
        parts.append(
            {"id": part.id or uuid4().hex, "name": part.name, "tag": part.tag or tag_of(part.name), "kind": part.kind}
        )
    for what in ("name", "tag"):
        seen: set[str] = set()
        for part in parts:
            key = part[what].casefold() if what == "name" else tag_key(part[what])
            if what == "tag" and key == TITLE:
                msg = f"A part cannot have the tag “{part[what]}”: it is kept for each item's title. Give it another."
                raise ListError(msg)
            if key in seen:
                msg = f"Two parts have the {what} “{part[what]}”: give each its own."
                raise ListError(msg)
            seen.add(key)
    return parts


def add_list(content: dict[str, Any], written: ListWrite) -> dict[str, Any]:
    lists = _stored_lists(content)
    if len(lists) >= MAX_LISTS:
        msg = f"A jurisdiction can have up to {MAX_LISTS} lists."
        raise ListError(msg)
    _check_name(content, written.name)
    new = {"id": uuid4().hex, "name": written.name, "parts": _parts(written.parts, []), "items": []}
    lists.append(new)
    return new


def update_list(
    content: dict[str, Any],
    list_id: str,
    written: ListWrite,
    *,
    parts_in_use: set[str],
) -> dict[str, Any]:
    """Rename a list and change its parts. A part a template prints cannot be removed,
    nor have its kind changed (ListInUseError). Items keep their values of the parts
    kept, as each part's kind holds them; a removed part's values go. A kind that cannot
    hold an item's value (too long, too many lines) is refused (ListError)."""
    raw = _stored_list(content, list_id)
    _check_name(content, written.name, other_than=list_id)
    before = {p["id"]: p for p in raw.get("parts") or []}
    parts = _parts(written.parts, list(before.values()))
    kept = {p["id"]: p for p in parts}
    for part_id in parts_in_use & set(before):
        if part_id not in kept:
            msg = f"The part “{before[part_id]['name']}” is printed by a template: it cannot be removed until no template prints it."
            raise ListInUseError(msg)
        if kept[part_id]["kind"] != before[part_id]["kind"]:
            msg = f"The part “{before[part_id]['name']}” is printed by a template: its kind cannot change until no template prints it."
            raise ListInUseError(msg)
    fitted = []
    for item in raw.get("items") or []:
        values = {
            part_id: _fitted(value, kept[part_id]["kind"])
            for part_id, value in (item.get("values") or {}).items()
            if part_id in kept
        }
        for part_id, value in values.items():
            problem = _value_problem(kept[part_id], value)
            if problem:
                msg = (
                    f"“{item.get('title')}” cannot keep its wording as the part's new kind: {problem} Shorten it first."
                )
                raise ListError(msg)
        fitted.append(values)
    # Only once every item fits: a refused change leaves them as they were.
    for item, values in zip(raw.get("items") or [], fitted, strict=True):
        item["values"] = values
    raw["name"] = written.name
    raw["parts"] = parts
    return raw


def _value_problem(part: dict[str, Any], value: Any) -> str | None:
    """Why a part cannot hold ``value``, if it cannot: its kind's form and limits."""
    name = part["name"]
    if part["kind"] == "lines":
        if not isinstance(value, list) or len(value) > MAX_LINES:
            return f"“{name}” takes up to {MAX_LINES} lines."
        if any(not isinstance(line, str) or len(line) > MAX_SHORT_TEXT for line in value):
            return f"A line of “{name}” is too long."
        return None
    limit = MAX_SHORT_TEXT if part["kind"] == "short_text" else MAX_LONG_TEXT
    if not isinstance(value, str) or len(value) > limit:
        return f"“{name}” is too long."
    return None


def _fitted(value: Any, kind: PartKind) -> str | list[str]:
    """A part's value as its (possibly changed) kind holds it."""
    if kind == "lines":
        return value if isinstance(value, list) else [line for line in str(value or "").splitlines() if line.strip()]
    return "\n".join(value) if isinstance(value, list) else str(value or "")


def delete_list(content: dict[str, Any], list_id: str) -> None:
    _stored_list(content, list_id)
    content["lists"] = [raw for raw in _stored_lists(content) if raw.get("id") != list_id]


def _item_record(raw: dict[str, Any], written: ItemWrite, item_id: str) -> dict[str, Any]:
    parts = {p["id"]: p for p in raw.get("parts") or []}
    unknown = [key for key in written.values if key not in parts]
    if unknown:
        msg = "The item has a value for a part this list does not have: reload the list."
        raise ListError(msg)
    values: dict[str, str | list[str]] = {}
    for part_id, value in written.values.items():
        problem = _value_problem(parts[part_id], value)
        if problem:
            raise ListError(problem)
        values[part_id] = value
    titles = {str(i.get("title", "")).casefold() for i in raw.get("items") or [] if i.get("id") != item_id}
    if written.title.casefold() in titles:
        msg = f"There is already an item called “{written.title}” in this list."
        raise ListError(msg)
    return {"id": item_id, "title": written.title, "values": values, "retired": written.retired}


def add_item(content: dict[str, Any], list_id: str, written: ItemWrite) -> dict[str, Any]:
    raw = _stored_list(content, list_id)
    items = raw.setdefault("items", [])
    if len(items) >= MAX_ITEMS:
        msg = f"A list can have up to {MAX_ITEMS} items."
        raise ListError(msg)
    item = _item_record(raw, written, uuid4().hex)
    items.append(item)
    return item


def update_item(content: dict[str, Any], list_id: str, item_id: str, written: ItemWrite) -> dict[str, Any]:
    raw = _stored_list(content, list_id)
    items = raw.get("items") or []
    for index, item in enumerate(items):
        if item.get("id") == item_id:
            # What the change leaves out stays as saved: retiring an item by its title
            # and ``retired`` alone keeps its wording, which decisions still print.
            kept: dict[str, Any] = {}
            if "values" not in written.model_fields_set:
                parts = {p["id"] for p in raw.get("parts") or []}
                kept["values"] = {k: v for k, v in (item.get("values") or {}).items() if k in parts}
            if "retired" not in written.model_fields_set:
                kept["retired"] = bool(item.get("retired"))
            items[index] = _item_record(raw, written.model_copy(update=kept), item_id)
            return items[index]
    msg = "No such item in this list."
    raise ListNotFoundError(msg)


def delete_item(content: dict[str, Any], list_id: str, item_id: str) -> None:
    raw = _stored_list(content, list_id)
    items = raw.get("items") or []
    if not any(i.get("id") == item_id for i in items):
        msg = "No such item in this list."
        raise ListNotFoundError(msg)
    raw["items"] = [i for i in items if i.get("id") != item_id]


def reorder_items(content: dict[str, Any], list_id: str, item_ids: list[str]) -> None:
    raw = _stored_list(content, list_id)
    items = {i.get("id"): i for i in raw.get("items") or []}
    if sorted(item_ids) != sorted(items):
        msg = "The list's items have changed: reload it and order them again."
        raise ListError(msg)
    raw["items"] = [items[i] for i in item_ids]


def list_record(lst: ContentList) -> dict[str, Any]:
    """A list as the admin area shows it."""
    return {
        "id": lst.id,
        "name": lst.name,
        "parts": [{"id": p.id, "name": p.name, "tag": p.tag, "kind": p.kind} for p in lst.parts],
        "items": [{"id": i.id, "title": i.title, "values": dict(i.values), "retired": i.retired} for i in lst.items],
    }

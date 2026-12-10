"""A jurisdiction's content lists: wording its Legal Text Manager keeps for templates.

A content list ("Hearing types", "Documents considered"...) belongs to one jurisdiction
and is never shared. It has parts, each with a name, a tag and a kind (short text, long
text or lines), and items: a title the judge chooses by, and a value for each part. A
template asks the judge to choose one or several items of a list, and its boxes print a
part of the items chosen (documents/uploaded_templates.py). New lists and parts are
content, not code: they need no release.

Lists are kept with the jurisdiction's legal wording (``document_content.content``,
under ``lists``). The legal wording the service has always had is offered as lists too,
built in and read from where it has always been kept, so nothing moves and the IAC's
decision prints as before:

- Legal frameworks, in every jurisdiction: their content and issues, in rank order.
- Hearing types and Anonymity, only where the jurisdiction uses the IAC's decision
  template: elsewhere they hold the bundled wording, which is the IAC's.

A built-in list's parts are fixed (the decision reads them by name), and its items are
edited where they always were.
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

LEGAL_FRAMEWORKS = "legal_frameworks"
HEARING_TYPES = "hearing_types"
ANONYMITY = "anonymity"
BUILT_IN = (LEGAL_FRAMEWORKS, HEARING_TYPES, ANONYMITY)

MAX_LISTS = 50
MAX_PARTS = 20
MAX_ITEMS = 500
MAX_NAME_LENGTH = 200
MAX_SHORT_TEXT = 2000
MAX_LONG_TEXT = 200_000
MAX_LINES = 200

# The IAC decision's way of removing a box (the anonymity text of no order): printed
# from a list, it is an empty part.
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
    built_in: bool = False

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


# The built-in lists ---------------------------------------------------------------------

_BUILT_IN_NAMES = {LEGAL_FRAMEWORKS: "Legal frameworks", HEARING_TYPES: "Hearing types", ANONYMITY: "Anonymity"}

# Their parts are the fields the IAC decision has always read, tagged as its Word file's boxes.
_BUILT_IN_PARTS: dict[str, tuple[Part, ...]] = {
    LEGAL_FRAMEWORKS: (
        Part("content", "Content", "LegalFramework", "long_text"),
        Part("issues", "Issues", "Issues", "lines"),
    ),
    HEARING_TYPES: (
        Part("hearing_title", "Hearing title", "HearingTitle", "short_text"),
        Part("hearing_description", "Description", "HearingDescription", "long_text"),
    ),
    ANONYMITY: (
        Part("header", "Header", "AnonymityHead", "short_text"),
        Part("identifier", "Identifier", "AnonymityOrder", "short_text"),
        Part("content", "Content", "AnonymityReasonsText", "long_text"),
        Part("order_header", "Order header", "AnonymityReasonsHeading", "short_text"),
        Part("order_text", "Order text", "AnonymityOrderText", "long_text"),
    ),
}


def _built_in_items(content: dict[str, Any], list_id: str) -> tuple[Item, ...]:
    parts = _BUILT_IN_PARTS[list_id]
    if list_id == LEGAL_FRAMEWORKS:
        rows = sorted(content.get("legal_frameworks") or [], key=lambda f: f.get("rank", 0))
    elif list_id == HEARING_TYPES:
        rows = content.get("hearing_types") or []
    else:
        rows = (content.get("anonymity") or {}).get("statuses") or []
    items = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        values: dict[str, str | list[str]] = {}
        for part in parts:
            raw = row.get(part.id)
            if part.kind == "lines":
                values[part.id] = [str(line).strip() for line in raw or [] if str(line).strip()]
            else:
                values[part.id] = str(raw or "")
        items.append(Item(id=str(row["id"]), title=str(row.get("title") or row["id"]), values=values))
    return tuple(items)


def _built_in(content: dict[str, Any], list_id: str) -> ContentList:
    return ContentList(
        id=list_id,
        name=_BUILT_IN_NAMES[list_id],
        parts=_BUILT_IN_PARTS[list_id],
        items=_built_in_items(content, list_id),
        built_in=True,
    )


# The jurisdiction's own lists, as stored -----------------------------------------------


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


def content_lists(content: dict[str, Any], *, decision_template: bool) -> list[ContentList]:
    """The jurisdiction's lists: the built-in ones it uses, then its own, in their order."""
    built_in = [LEGAL_FRAMEWORKS, *((HEARING_TYPES, ANONYMITY) if decision_template else ())]
    own = [_own(raw) for raw in content.get("lists") or [] if isinstance(raw, dict)]
    return [_built_in(content, list_id) for list_id in built_in] + [o for o in own if o is not None]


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


# Writing a jurisdiction's own lists ------------------------------------------------------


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
    if list_id in BUILT_IN:
        msg = "This list is built in: its items are edited in its own section."
        raise ListError(msg)
    for raw in _stored_lists(content):
        if isinstance(raw, dict) and raw.get("id") == list_id:
            return raw
    msg = "No such list in this jurisdiction."
    raise ListNotFoundError(msg)


def _check_name(content: dict[str, Any], name: str, *, decision_template: bool, other_than: str | None = None) -> None:
    """A list's name is its own in the jurisdiction: the names of the built-in lists it
    has are taken (a jurisdiction without the decision template can have its own
    Hearing types)."""
    built_in = [LEGAL_FRAMEWORKS, *((HEARING_TYPES, ANONYMITY) if decision_template else ())]
    taken = {_BUILT_IN_NAMES[list_id].casefold() for list_id in built_in} | {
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


def add_list(content: dict[str, Any], written: ListWrite, *, decision_template: bool = False) -> dict[str, Any]:
    lists = _stored_lists(content)
    if len(lists) >= MAX_LISTS:
        msg = f"A jurisdiction can have up to {MAX_LISTS} lists."
        raise ListError(msg)
    _check_name(content, written.name, decision_template=decision_template)
    new = {"id": uuid4().hex, "name": written.name, "parts": _parts(written.parts, []), "items": []}
    lists.append(new)
    return new


def update_list(
    content: dict[str, Any],
    list_id: str,
    written: ListWrite,
    *,
    parts_in_use: set[str],
    decision_template: bool = False,
) -> dict[str, Any]:
    """Rename a list and change its parts. A part a template prints cannot be removed,
    nor have its kind changed (ListInUseError). Items keep their values of the parts
    kept, as each part's kind holds them; a removed part's values go. A kind that cannot
    hold an item's value (too long, too many lines) is refused (ListError)."""
    raw = _stored_list(content, list_id)
    _check_name(content, written.name, decision_template=decision_template, other_than=list_id)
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
        "built_in": lst.built_in,
        "parts": [{"id": p.id, "name": p.name, "tag": p.tag, "kind": p.kind} for p in lst.parts],
        "items": [{"id": i.id, "title": i.title, "values": dict(i.values), "retired": i.retired} for i in lst.items],
    }

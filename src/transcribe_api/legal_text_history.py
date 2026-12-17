"""Who changed a jurisdiction's legal wording, when, and what it was before (DIAAT-527).

Every save in the Legal Text Manager (api/routes_dictation_privileged.py, _write_content)
adds a LegalTextChange, numbered from 1 for each jurisdiction: who saved it, when, and what
it changed, worked out from the wording as it was and as it is saved, in the same
transaction and under the same lock as the save (content_loader.document_content_in), so it
is what was really there. A save that changes nothing adds none.

What a save changed (``changes``) is a list of entries, each naming its list and, for an
item, the item (``item_id``, and ``item_title``, as they were then, so a later rename or delete leaves
the entry as it was), and ``field``: what changed, in plain words ("Title", a part's name,
"Retired"...), with ``before`` and ``after``: text, lines, yes/no, or None where there was
none (added, deleted, or empty). ``change`` says whether the list or item was added,
deleted or changed.

The history starts with this release's first save of each jurisdiction's wording; saves by
the previous release's pods while this one rolls out are not recorded. Nothing is ever
removed from it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlmodel import Session, func, select

from transcribe_api.documents.content_lists import ContentList, Item, Part, by_id, content_lists
from transcribe_api.domain.models_dictation import LegalTextChange, User

Change = Literal["added", "deleted", "changed"]
Value = str | list[str] | bool | None

_KIND_NAMES = {"short_text": "short text", "long_text": "long text", "lines": "lines"}

# How many saves a page of the history has, at most.
MAX_PAGE = 100


def _part_text(part: Part) -> str:
    return f"{part.name} ({_KIND_NAMES.get(part.kind, part.kind)}, Word tag {part.tag})"


def _shown(value: Any) -> Value:
    """A value as the history keeps it: None for nothing (no value, empty text, no lines)."""
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, list):
        return [str(v) for v in value]
    return value


class _Entries:
    def __init__(self) -> None:
        self.out: list[dict[str, Any]] = []

    def add(
        self,
        lst: ContentList,
        field: str,
        before: Any,
        after: Any,
        *,
        change: Change = "changed",
        item: Item | None = None,
    ) -> None:
        before, after = _shown(before), _shown(after)
        if before == after and change == "changed":
            return
        self.out.append(
            {
                "list_id": lst.id,
                "list_name": lst.name,
                "item_id": item.id if item else None,
                "item_title": item.title if item else None,
                "change": change,
                "field": field,
                "before": before,
                "after": after,
            }
        )


def _whole_item(entries: _Entries, lst: ContentList, item: Item, change: Change) -> None:
    """An item added or deleted: its title and every part it has, so what it held stays
    known once it is gone."""
    added = change == "added"
    for field, value in (("Title", item.title), *((p.name, item.values.get(p.id)) for p in lst.parts)):
        if _shown(value) is not None:
            entries.add(lst, field, None if added else value, value if added else None, change=change, item=item)
    if item.retired:
        entries.add(lst, "Retired", None if added else True, True if added else None, change=change, item=item)


def _changed_item(entries: _Entries, lst: ContentList, was: Item, now: Item, parts: list[Part]) -> None:
    entries.add(lst, "Title", was.title, now.title, item=now)
    for part in parts:
        entries.add(lst, part.name, was.values.get(part.id), now.values.get(part.id), item=now)
    if was.retired != now.retired:
        entries.add(lst, "Retired", was.retired, now.retired, item=now)


def _changed_list(entries: _Entries, was: ContentList, now: ContentList) -> None:
    entries.add(now, "List name", was.name, now.name)
    old_parts = {p.id: p for p in was.parts}
    new_parts = {p.id: p for p in now.parts}
    for part in now.parts:
        before = old_parts.get(part.id)
        if before is None:
            entries.add(now, "Part", None, _part_text(part), change="added")
        else:
            entries.add(now, "Part", _part_text(before), _part_text(part))
    removed = [p for p in was.parts if p.id not in new_parts]
    for part in removed:
        entries.add(now, "Part", _part_text(part), None, change="deleted")
    kept = [p.id for p in now.parts if p.id in old_parts]
    if [p.id for p in was.parts if p.id in new_parts] != kept:
        entries.add(
            now,
            "Order of parts",
            [p.name for p in was.parts if p.id in new_parts],
            [p.name for p in now.parts if p.id in old_parts],
        )
    # An item's text is compared for every part it had or has: a removed part's text
    # goes with it (content_lists.update_list), so it is kept here, against None.
    parts = [*now.parts, *removed]
    old_items = {i.id: i for i in was.items}
    new_items = {i.id: i for i in now.items}
    kept_before = [i.title for i in was.items if i.id in new_items]
    kept_after = [i.title for i in now.items if i.id in old_items]
    if [i.id for i in was.items if i.id in new_items] != [i.id for i in now.items if i.id in old_items]:
        entries.add(now, "Order of items", kept_before, kept_after)
    for item in now.items:
        before_item = old_items.get(item.id)
        if before_item is None:
            _whole_item(entries, now, item, "added")
        else:
            _changed_item(entries, now, before_item, item, parts)
    for item in was.items:
        if item.id not in new_items:
            _whole_item(entries, was, item, "deleted")


def changes(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """What a save changed in the wording: each list, part and item, with what it was and
    what it became, in the order of the lists, parts and items as saved (those deleted
    after them). Empty when nothing changed."""
    old = by_id(content_lists(before))
    new = by_id(content_lists(after))
    entries = _Entries()
    for list_id, now in new.items():
        was = old.get(list_id)
        if was is None:
            entries.add(now, "List name", None, now.name, change="added")
            for part in now.parts:
                entries.add(now, "Part", None, _part_text(part), change="added")
            for item in now.items:
                _whole_item(entries, now, item, "added")
        else:
            _changed_list(entries, was, now)
    for list_id, was in old.items():
        if list_id not in new:
            entries.add(was, "List name", was.name, None, change="deleted")
            for part in was.parts:
                entries.add(was, "Part", _part_text(part), None, change="deleted")
            for item in was.items:
                _whole_item(entries, was, item, "deleted")
    return entries.out


def record(
    session: Session,
    jurisdiction_id: UUID,
    before: dict[str, Any],
    after: dict[str, Any],
    saved_by: UUID | None,
) -> None:
    """Before a save's commit, under its lock on the wording: what it changes, as the
    jurisdiction's next change. Written by the save's commit, with it."""
    found = changes(before, after)
    if not found:
        return
    with session.no_autoflush:
        number: int = session.exec(
            select(func.coalesce(func.max(LegalTextChange.number), 0)).where(
                LegalTextChange.jurisdiction_id == jurisdiction_id
            )
        ).one()
    session.add(
        LegalTextChange(
            jurisdiction_id=jurisdiction_id,
            number=number + 1,
            changes=found,
            saved_by=saved_by,
            saved_at=datetime.now(UTC),
        )
    )


def history(
    session: Session, jurisdiction_id: UUID, *, before: int | None = None, limit: int = 50
) -> tuple[list[dict[str, Any]], bool]:
    """The jurisdiction's saves, newest first: who saved each, when, and what it changed;
    ``limit`` of them, older than number ``before`` if it is given. And whether there are
    older ones."""
    limit = max(1, min(limit, MAX_PAGE))
    query = select(LegalTextChange).where(LegalTextChange.jurisdiction_id == jurisdiction_id)
    if before is not None:
        query = query.where(LegalTextChange.number < before)
    rows = session.exec(query.order_by(LegalTextChange.number.desc()).limit(limit + 1)).all()  # type: ignore[attr-defined]
    page = rows[:limit]
    savers = {r.saved_by for r in page if r.saved_by is not None}
    users = {u.id: u for u in session.exec(select(User).where(User.id.in_(savers))).all()} if savers else {}  # type: ignore[attr-defined]
    entries = []
    for row in page:
        user = users.get(row.saved_by) if row.saved_by else None
        entries.append(
            {
                "number": row.number,
                "saved_at": row.saved_at,
                "saved_by": {"id": str(user.id), "email": user.email, "name": user.name} if user else None,
                "changes": row.changes,
            }
        )
    return entries, len(rows) > limit

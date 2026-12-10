"""Legal wording kept apart becomes content lists like any other.

Before content lists, a jurisdiction's legal wording had three fixed parts, read by the IAC's
built-in decision template: legal frameworks (``legal_frameworks``), hearing types
(``hearing_types``) and anonymity text (``anonymity.statuses``). The decision template is gone,
and with it any list a jurisdiction has without making it. This moves each jurisdiction's
wording into its ``lists``, with the parts the decision read, so nothing typed is lost:

- legal frameworks, where the jurisdiction has any, in rank order: "Legal frameworks", with the
  id ``legal_frameworks`` that templates saved before content lists still name;
- hearing types and anonymity text, only where the jurisdiction used the decision template:
  elsewhere they were the bundled copy of the IAC's, never shown, and are dropped.

Each becomes the jurisdiction's own list: renamed, changed or deleted as any other. The three
keys are removed. Content only, no schema change: pods of the previous release read the
jurisdiction's lists as before, and find no legal wording kept apart. The downgrade puts the
three lists back where that release reads them (with the decision template setting, where a
settings save since dropped it), and refuses to (naming what) where a list has
wording that release has no place for: a part added since, with text in it.

The table is locked against changes while its rows are rewritten (as 0011 and 0013 do: retried
until free), so a pod of the previous release saving wording meanwhile waits rather than being
overwritten. Plain reads go on.

It reads each row to rewrite it, so it runs against a database only: offline (``--sql``) it
writes nothing, as there is no schema to change. The service migrates online at startup.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-10
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

# EXCLUSIVE: no writes and no row locks (a wording change takes FOR UPDATE, a template save
# FOR SHARE) while the rows are rewritten; plain reads go on. Taken only once those finish.
LOCK = "LOCK TABLE document_content IN EXCLUSIVE MODE"
LOCK_TIMEOUT = "500ms"
LOCK_ATTEMPTS = 120
LOCK_NOT_AVAILABLE = "55P03"

DECISION_TEMPLATE = "iac_decision"
LEGAL_FRAMEWORKS = "legal_frameworks"
HEARING_TYPES = "hearing_types"
ANONYMITY = "anonymity"

# Each list: its name, and its parts as (id, name, Word tag, kind); a part's id is the key the
# wording had it under.
LISTS: dict[str, tuple[str, tuple[tuple[str, str, str, str], ...]]] = {
    LEGAL_FRAMEWORKS: (
        "Legal frameworks",
        (("content", "Content", "LegalFramework", "long_text"), ("issues", "Issues", "Issues", "lines")),
    ),
    HEARING_TYPES: (
        "Hearing types",
        (
            ("hearing_title", "Hearing title", "HearingTitle", "short_text"),
            ("hearing_description", "Description", "HearingDescription", "long_text"),
        ),
    ),
    ANONYMITY: (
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
KEPT_APART = (LEGAL_FRAMEWORKS, HEARING_TYPES, ANONYMITY)


def _rows(content: dict[str, Any], list_id: str) -> list[dict[str, Any]]:
    if list_id == ANONYMITY:
        found = (content.get(ANONYMITY) or {}).get("statuses") if isinstance(content.get(ANONYMITY), dict) else None
    else:
        found = content.get(list_id)
    rows = [row for row in found or [] if isinstance(row, dict) and row.get("id")]
    if list_id == LEGAL_FRAMEWORKS:
        rows.sort(key=lambda row: row.get("rank") or 0)
    return rows


def _as_list(list_id: str, rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    _, parts = LISTS[list_id]
    items = []
    for row in rows:
        values: dict[str, Any] = {}
        for part_id, _, _, kind in parts:
            raw = row.get(part_id)
            if kind == "lines":
                values[part_id] = [str(line).strip() for line in raw or [] if str(line).strip()]
            else:
                values[part_id] = str(raw or "")
        items.append(
            {"id": str(row["id"]), "title": str(row.get("title") or row["id"]), "values": values, "retired": False}
        )
    return {
        "id": list_id,
        "name": name,
        "parts": [{"id": part_id, "name": n, "tag": tag, "kind": kind} for part_id, n, tag, kind in parts],
        "items": items,
    }


def as_lists(content: dict[str, Any], *, decision_template: bool) -> dict[str, Any]:
    """``content`` with its legal wording kept apart moved into its lists."""
    lists = [raw for raw in content.get("lists") or [] if isinstance(raw, dict)]
    ids = {raw.get("id") for raw in lists}
    names = {str(raw.get("name", "")).casefold() for raw in lists}
    for list_id in (LEGAL_FRAMEWORKS, *((HEARING_TYPES, ANONYMITY) if decision_template else ())):
        rows = _rows(content, list_id)
        if not rows or list_id in ids:
            continue
        name = LISTS[list_id][0]
        if name.casefold() in names:  # a list of the jurisdiction's own already has the name
            name = f"{name} (kept before content lists)"
        lists.append(_as_list(list_id, rows, name))
        names.add(name.casefold())
    moved = {key: value for key, value in content.items() if key not in KEPT_APART}
    moved["lists"] = lists
    return moved


class LossyDowngradeError(RuntimeError):
    """The previous release has no place for some of the wording: refused, not dropped."""


def _not_kept(raw: dict[str, Any], list_id: str) -> list[str]:
    """The parts of the list, added since, that the previous release would drop with text in them."""
    kept = {part_id for part_id, _, _, _ in LISTS[list_id][1]}
    names = {part.get("id"): part.get("name") or part.get("id") for part in raw.get("parts") or []}
    return [
        str(names[part_id])
        for part_id in names
        if part_id not in kept
        and any(_has_text((item.get("values") or {}).get(part_id)) for item in raw.get("items") or [])
    ]


def _has_text(value: Any) -> bool:
    if isinstance(value, list):
        return any(str(line).strip() for line in value)
    return bool(str(value or "").strip())


def _as_kind(value: Any, kind: str) -> Any:
    """A part's value as the previous release reads it, whatever kind the part has since been
    given: lines as a list (a text, one per line), any other kind as a text (lines joined)."""
    if kind == "lines":
        if isinstance(value, list):
            return [str(line).strip() for line in value if str(line).strip()]
        return [line.strip() for line in str(value or "").splitlines() if line.strip()]
    if isinstance(value, list):
        return "\n".join(str(line) for line in value)
    # Never null: the previous release appends to these (an item saved with a title only, or
    # a part removed since, has no value).
    return str(value or "")


def kept_apart(content: dict[str, Any]) -> dict[str, Any]:
    """``content`` as the previous release keeps it: the three lists back as its legal wording.

    Raises LossyDowngradeError where one of them has wording in a part added since."""
    lists = [raw for raw in content.get("lists") or [] if isinstance(raw, dict)]
    by_id = {raw.get("id"): raw for raw in lists}
    lost = [
        f"{by_id[list_id].get('name') or list_id}: {', '.join(parts)}"
        for list_id in KEPT_APART
        if list_id in by_id and (parts := _not_kept(by_id[list_id], list_id))
    ]
    if lost:
        raise LossyDowngradeError(
            "The previous release has no place for the wording in these parts, added since: "
            + "; ".join(lost)
            + ". Move it into the list's original parts, or remove it, before downgrading."
        )

    def rows(list_id: str) -> list[dict[str, Any]]:
        raw = by_id.get(list_id) or {}
        parts = LISTS[list_id][1]
        out = []
        items = list(raw.get("items") or [])
        ids = {str(item.get("id")) for item in items}
        items.extend(
            item
            for item in _as_list(list_id, _rows(content, list_id), "")["items"]
            if item["id"] not in ids
        )
        for rank, item in enumerate(items, start=1):
            values = item.get("values") or {}
            row = {
                "id": item.get("id"),
                "title": item.get("title"),
                **{part_id: _as_kind(values.get(part_id), kind) for part_id, _, _, kind in parts},
            }
            if list_id == LEGAL_FRAMEWORKS:
                row["rank"] = rank
                row["issues"] = row.get("issues") or []
            out.append(row)
        return out

    back = dict(content)
    back[LEGAL_FRAMEWORKS] = rows(LEGAL_FRAMEWORKS)
    back[HEARING_TYPES] = rows(HEARING_TYPES)
    back[ANONYMITY] = {"statuses": rows(ANONYMITY)}
    back["lists"] = [raw for raw in lists if raw.get("id") not in KEPT_APART]
    return back


def _json(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


def _lock(bind) -> None:
    """Take LOCK, retrying in a savepoint until it is free (0013's ``_lock``)."""
    bind.execute(sa.text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    for attempt in range(1, LOCK_ATTEMPTS + 1):
        savepoint = bind.begin_nested()
        try:
            bind.execute(sa.text(LOCK))
        except sa.exc.OperationalError as exc:
            savepoint.rollback()
            if getattr(exc.orig, "pgcode", None) != LOCK_NOT_AVAILABLE or attempt == LOCK_ATTEMPTS:
                raise
            logger.info("0021: document_content busy, trying again (attempt %d)", attempt)
            time.sleep(0.25)
        else:
            savepoint.commit()
            return


def _each_row(change) -> None:
    if op.get_context().as_sql:
        return  # offline: the rows are only there online (see the module's docstring)
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        _lock(bind)
    rows = bind.execute(
        sa.text(
            "SELECT d.id, d.content, j.id, j.settings FROM document_content d"
            " LEFT JOIN jurisdiction j ON j.id = d.jurisdiction_id"
        )
    ).all()
    postgres = bind.dialect.name == "postgresql"
    cast = "CAST(:content AS jsonb)" if postgres else ":content"
    for row_id, content, jurisdiction_id, settings in rows:
        decision_template = _json(settings).get("template") == DECISION_TEMPLATE
        before = _json(content)
        try:
            changed = change(before, decision_template=decision_template)
        except LossyDowngradeError as exc:
            raise LossyDowngradeError(f"document_content row {row_id}: {exc}") from exc
        bind.execute(
            sa.text(f"UPDATE document_content SET content = {cast} WHERE id = :id"),
            {"content": json.dumps(changed), "id": row_id},
        )
        if change is _back and jurisdiction_id is not None and not decision_template and _decision_lists(before):
            # A settings save since the upgrade dropped the retired setting. The previous
            # release reads hearing types and anonymity only with it (and upgrading again
            # would drop them without it): put it back. That key alone, merged into the
            # settings as they are when written (the lock is on document_content, not
            # jurisdiction), so a settings save meanwhile keeps the rest.
            merged = (
                "settings || jsonb_build_object('template', CAST(:template AS text))"
                if postgres
                else "json_set(settings, '$.template', :template)"
            )
            bind.execute(
                sa.text(f"UPDATE jurisdiction SET settings = {merged} WHERE id = :id"),
                {"template": DECISION_TEMPLATE, "id": jurisdiction_id},
            )


def _decision_lists(content: dict[str, Any]) -> bool:
    """Whether the jurisdiction has the lists only the decision template had: hearing types or
    anonymity text (their ids are 0021's; a list made since gets an id of its own)."""
    return any(
        isinstance(raw, dict) and raw.get("id") in (HEARING_TYPES, ANONYMITY) for raw in content.get("lists") or []
    )


def upgrade() -> None:
    _each_row(as_lists)


def _back(content: dict[str, Any], *, decision_template: bool) -> dict[str, Any]:
    del decision_template  # the previous release keeps all three wherever it is
    return kept_apart(content)


def downgrade() -> None:
    _each_row(_back)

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
three lists back where that release reads them.

It reads each row to rewrite it, so it runs against a database only: offline (``--sql``) it
writes nothing, as there is no schema to change. The service migrates online at startup.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-10
"""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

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


def kept_apart(content: dict[str, Any]) -> dict[str, Any]:
    """``content`` as the previous release keeps it: the three lists back as its legal wording."""
    lists = [raw for raw in content.get("lists") or [] if isinstance(raw, dict)]
    by_id = {raw.get("id"): raw for raw in lists}

    def rows(list_id: str) -> list[dict[str, Any]]:
        raw = by_id.get(list_id) or {}
        part_ids = [part_id for part_id, _, _, _ in LISTS[list_id][1]]
        out = []
        for rank, item in enumerate(raw.get("items") or [], start=1):
            values = item.get("values") or {}
            row = {"id": item.get("id"), "title": item.get("title"), **{p: values.get(p) for p in part_ids}}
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


def _each_row(change) -> None:
    if op.get_context().as_sql:
        return  # offline: the rows are only there online (see the module's docstring)
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT d.id, d.content, j.settings FROM document_content d"
            " LEFT JOIN jurisdiction j ON j.id = d.jurisdiction_id"
        )
    ).all()
    cast = "CAST(:content AS jsonb)" if bind.dialect.name == "postgresql" else ":content"
    for row_id, content, settings in rows:
        decision_template = _json(settings).get("template") == "iac_decision"
        changed = change(_json(content), decision_template=decision_template)
        bind.execute(
            sa.text(f"UPDATE document_content SET content = {cast} WHERE id = :id"),
            {"content": json.dumps(changed), "id": row_id},
        )


def upgrade() -> None:
    _each_row(as_lists)


def _back(content: dict[str, Any], *, decision_template: bool) -> dict[str, Any]:
    del decision_template  # the previous release keeps all three wherever it is
    return kept_apart(content)


def downgrade() -> None:
    _each_row(_back)

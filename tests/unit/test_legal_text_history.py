"""DIAAT-527: the history of a jurisdiction's legal wording, kept as its Legal Text Manager
saves it (legal_text_history.py): who changed it, when, and what each list, part and item
was before and became, newest first, never removed.
"""

from __future__ import annotations

import copy

import pytest
from sqlmodel import Session, select

from tests.unit.test_jurisdiction_legal_wording import ET, IAC, IAC_WORDING, LISTS, client, make_world
from transcribe_api import legal_text_history as h
from transcribe_api.domain.models_dictation import LegalTextChange

pytestmark = pytest.mark.real_jurisdictions


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    """The IAC (its wording saved), the ET, and their users (test_jurisdiction_legal_wording)."""
    return make_world(jurisdiction_db, monkeypatch)


HISTORY = "/api/admin/document-content/history"
HEARINGS = IAC_WORDING["lists"][0]


def _wording(*lists):
    return {"lists": [copy.deepcopy(lst) for lst in lists]}


def _changed(**changes):
    """The IAC's hearing types, with its one item changed."""
    lst = copy.deepcopy(HEARINGS)
    lst["items"][0].update(changes)
    return lst


def _entry(field, before, after, *, change="changed", item="Face to face", item_id="face_to_face"):
    return {
        "list_id": "hearing_types",
        "list_name": "Hearing types",
        "item_id": item_id,
        "item_title": item,
        "change": change,
        "field": field,
        "before": before,
        "after": after,
    }


# What a save changed ----------------------------------------------------------------


def test_nothing_changed_is_no_change():
    assert h.changes(_wording(HEARINGS), _wording(HEARINGS)) == []
    assert h.changes({}, {}) == []


def test_an_items_text_is_told_with_what_it_was_and_became():
    after = _wording(_changed(values={"hearing_description": "By video."}))
    assert h.changes(_wording(HEARINGS), after) == [_entry("Description", "In person.", "By video.")]


def test_an_items_title_and_retiring_it_are_told():
    after = _wording(_changed(title="In person", retired=True))
    assert h.changes(_wording(HEARINGS), after) == [
        _entry("Title", "Face to face", "In person", item="In person"),
        _entry("Retired", False, True, item="In person"),
    ]


def test_an_item_added_or_deleted_is_told_with_all_it_holds():
    lst = copy.deepcopy(HEARINGS)
    lst["items"].append(
        {"id": "video", "title": "Video", "values": {"hearing_description": "By video."}, "retired": False}
    )
    added = h.changes(_wording(HEARINGS), _wording(lst))
    assert added == [
        _entry("Title", None, "Video", change="added", item="Video", item_id="video"),
        _entry("Description", None, "By video.", change="added", item="Video", item_id="video"),
    ]
    deleted = h.changes(_wording(lst), _wording(HEARINGS))
    assert deleted == [
        _entry("Title", "Video", None, change="deleted", item="Video", item_id="video"),
        _entry("Description", "By video.", None, change="deleted", item="Video", item_id="video"),
    ]


def test_a_new_order_is_told_by_the_items_titles():
    lst = copy.deepcopy(HEARINGS)
    lst["items"].append({"id": "video", "title": "Video", "values": {}, "retired": False})
    turned = copy.deepcopy(lst)
    turned["items"].reverse()
    assert h.changes(_wording(lst), _wording(turned)) == [
        {
            **_entry("Order of items", ["Face to face", "Video"], ["Video", "Face to face"]),
            "item_id": None,
            "item_title": None,
        }
    ]


def test_a_list_renamed_and_its_parts_changed_are_told():
    lst = copy.deepcopy(HEARINGS)
    lst["name"] = "Hearings"
    lst["parts"][0]["name"] = "Wording"
    lst["parts"].append({"id": "notes", "name": "Notes", "tag": "Notes", "kind": "lines"})
    found = h.changes(_wording(HEARINGS), _wording(lst))
    common = {"list_id": "hearing_types", "list_name": "Hearings", "item_id": None, "item_title": None}
    assert found == [
        {**common, "change": "changed", "field": "List name", "before": "Hearing types", "after": "Hearings"},
        {
            **common,
            "change": "changed",
            "field": "Part",
            "before": "Description (long text, Word tag HearingDescription)",
            "after": "Wording (long text, Word tag HearingDescription)",
        },
        {**common, "change": "added", "field": "Part", "before": None, "after": "Notes (lines, Word tag Notes)"},
    ]


def test_a_new_order_of_parts_is_told_by_their_names():
    lst = copy.deepcopy(HEARINGS)
    lst["parts"].append({"id": "notes", "name": "Notes", "tag": "Notes", "kind": "lines"})
    turned = copy.deepcopy(lst)
    turned["parts"].reverse()
    assert h.changes(_wording(lst), _wording(turned)) == [
        {
            **_entry("Order of parts", ["Description", "Notes"], ["Notes", "Description"]),
            "item_id": None,
            "item_title": None,
        }
    ]


def test_a_part_removed_keeps_the_text_each_item_held_in_it():
    without = copy.deepcopy(HEARINGS)
    without["parts"] = []
    without["items"][0]["values"] = {}
    found = h.changes(_wording(HEARINGS), _wording(without))
    assert [(e["item_title"], e["change"], e["field"], e["before"], e["after"]) for e in found] == [
        (None, "deleted", "Part", "Description (long text, Word tag HearingDescription)", None),
        ("Face to face", "changed", "Description", "In person.", None),
    ]


def test_a_list_deleted_keeps_what_its_items_held():
    found = h.changes(_wording(HEARINGS), {"lists": []})
    assert [(e["change"], e["field"], e["before"], e["after"]) for e in found] == [
        ("deleted", "List name", "Hearing types", None),
        ("deleted", "Part", "Description (long text, Word tag HearingDescription)", None),
        ("deleted", "Title", "Face to face", None),
        ("deleted", "Description", "In person.", None),
    ]


# Over the API --------------------------------------------------------------------------


def _hearing_item(world):
    return client(world, world.ltm).get(LISTS, headers=IAC).json()["lists"][0]["items"][0]


def _save_item(world, user, **changes):
    item = {k: v for k, v in _hearing_item(world).items() if k != "id"} | changes
    response = client(world, user).put(f"{LISTS}/hearing_types/items/face_to_face", json=item, headers=IAC)
    assert response.status_code == 200, response.text


def test_each_save_is_kept_newest_first_with_who_when_and_what(world):
    _save_item(world, world.ltm, values={"hearing_description": "By video."})
    _save_item(world, world.iac_ltm2, values={"hearing_description": "On the papers."})

    response = client(world, world.ltm).get(HISTORY, headers=IAC)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["more"] is False
    newest, first = body["saves"]
    assert (newest["number"], first["number"]) == (2, 1)
    assert newest["saved_by"]["id"] == str(world.iac_ltm2.id)
    assert first["saved_by"]["id"] == str(world.ltm.id)
    assert newest["saved_at"] >= first["saved_at"]
    # The earlier change stays as it was after a later one.
    assert first["changes"] == [_entry("Description", "In person.", "By video.")]
    assert newest["changes"] == [_entry("Description", "By video.", "On the papers.")]


def test_a_save_that_changes_nothing_or_is_refused_adds_nothing(world):
    _save_item(world, world.ltm)  # as it is
    refused = client(world, world.ltm).delete(f"{LISTS}/no_such_list", headers=IAC)
    assert refused.status_code == 404
    assert client(world, world.ltm).get(HISTORY, headers=IAC).json() == {"saves": [], "more": False}


def test_the_history_comes_a_page_at_a_time(world):
    for text in ("One.", "Two.", "Three."):
        _save_item(world, world.ltm, values={"hearing_description": text})
    c = client(world, world.ltm)

    page = c.get(HISTORY, params={"limit": 2}, headers=IAC).json()
    assert ([s["number"] for s in page["saves"]], page["more"]) == ([3, 2], True)
    older = c.get(HISTORY, params={"limit": 2, "before": 2}, headers=IAC).json()
    assert ([s["number"] for s in older["saves"]], older["more"]) == ([1], False)


def test_each_jurisdiction_sees_its_own_history_only(world):
    _save_item(world, world.ltm, values={"hearing_description": "By video."})
    made = client(world, world.et_ltm).post(
        LISTS, json={"name": "Outcomes", "parts": [{"name": "Wording", "kind": "long_text"}]}, headers=ET
    )
    assert made.status_code == 201, made.text

    et = client(world, world.et_ltm).get(HISTORY, headers=ET).json()["saves"]
    assert [c["field"] for s in et for c in s["changes"]] == ["List name", "Part"]
    assert et[0]["number"] == 1
    iac = client(world, world.ltm).get(HISTORY, headers=IAC).json()["saves"]
    assert [s["changes"][0]["list_name"] for s in iac] == ["Hearing types"]
    with Session(world.engine) as session:
        assert len(session.exec(select(LegalTextChange)).all()) == 2


@pytest.mark.parametrize("who", ["iac_jadmin", "iac_judge", "et_ltm"])
def test_only_the_jurisdictions_legal_text_managers_see_it(world, who):
    assert client(world, getattr(world, who)).get(HISTORY, headers=IAC).status_code == 403

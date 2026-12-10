"""A jurisdiction's content lists: wording its Legal Text Manager keeps for templates
(documents/content_lists.py)."""

from __future__ import annotations

import pytest

from transcribe_api.documents import content_lists as cl

# Wording as releases before content lists kept it, which migration 0021 moves into lists.
KEPT_APART = {
    "legal_frameworks": [{"id": "first", "title": "First", "content": "A", "issues": [], "rank": 1}],
    "hearing_types": [{"id": "cvp", "title": "Video (CVP)", "hearing_title": "Remote hearing"}],
    "anonymity": {"statuses": [{"id": "none", "title": "No order", "content": "[DELETE]"}]},
}


def _hearing_list() -> cl.ListWrite:
    return cl.ListWrite(
        name="Documents considered",
        parts=[
            cl.PartWrite(name="Heading", kind="short_text"),
            cl.PartWrite(name="Text", kind="long_text"),
            cl.PartWrite(name="Pages", kind="lines"),
        ],
    )


def test_a_jurisdiction_has_only_the_lists_it_made():
    """Nothing is built in: wording kept apart before content lists is not a list."""
    assert cl.content_lists(KEPT_APART) == []
    assert cl.content_lists({}) == []


def test_an_items_value_written_as_nothing_here_prints_nothing():
    """How the anonymity text kept before content lists said "nothing here", kept by 0021."""
    content = {
        "lists": [
            {
                "id": "anonymity",
                "name": "Anonymity",
                "parts": [{"id": "content", "name": "Content", "tag": "AnonymityReasonsText", "kind": "long_text"}],
                "items": [{"id": "none", "title": "No order", "values": {"content": " [DELETE] "}}],
            }
        ]
    }
    (anonymity,) = cl.content_lists(content)
    assert anonymity.item("none").value("content") == ""


def test_a_new_list_has_parts_tagged_from_their_names():
    content: dict = {}
    added = cl.add_list(content, _hearing_list())
    assert [(p["name"], p["tag"], p["kind"]) for p in added["parts"]] == [
        ("Heading", "Heading", "short_text"),
        ("Text", "Text", "long_text"),
        ("Pages", "Pages", "lines"),
    ]
    assert [lst.name for lst in cl.content_lists(content)] == ["Documents considered"]


@pytest.mark.parametrize(
    ("name", "tag"),
    [("Hearing title", "HearingTitle"), ("judge's  name", "JudgeSName"), ("2nd part", "Part2ndPart"), ("!!", "Part")],
)
def test_a_parts_tag_is_its_name_as_a_word_tag(name, tag):
    assert cl.tag_of(name) == tag


def test_list_names_and_part_names_and_tags_are_each_their_own():
    content: dict = {}
    cl.add_list(content, _hearing_list())
    with pytest.raises(cl.ListError, match="already a list called"):
        cl.add_list(content, cl.ListWrite(name="documents CONSIDERED"))
    # No name is kept for a list the jurisdiction does not have.
    for name in ("Legal frameworks", "Hearing types", "Anonymity"):
        assert cl.add_list(content, cl.ListWrite(name=name))["name"] == name
    twice = cl.ListWrite(
        name="Other", parts=[cl.PartWrite(name="A", kind="short_text"), cl.PartWrite(name="a", kind="lines")]
    )
    with pytest.raises(cl.ListError, match="Two parts have the name"):
        cl.add_list(content, twice)
    same_tag = cl.ListWrite(
        name="Other",
        parts=[cl.PartWrite(name="A", tag="X", kind="short_text"), cl.PartWrite(name="B", tag="x", kind="lines")],
    )
    with pytest.raises(cl.ListError, match="Two parts have the tag"):
        cl.add_list(content, same_tag)
    with pytest.raises(cl.ListError, match="kept for each item's title"):
        cl.add_list(content, cl.ListWrite(name="Other", parts=[cl.PartWrite(name="Title", kind="short_text")]))


def test_a_part_cannot_be_sent_twice():
    content: dict = {}
    lst = cl.add_list(content, _hearing_list())
    part = lst["parts"][0]["id"]
    twice = cl.ListWrite(
        name="Documents considered",
        parts=[cl.PartWrite(id=part, name="A", kind="short_text"), cl.PartWrite(id=part, name="B", kind="lines")],
    )
    with pytest.raises(cl.ListError, match="twice"):
        cl.update_list(content, lst["id"], twice, parts_in_use=set())


def test_items_hold_a_value_for_each_part_of_its_kind():
    content: dict = {}
    lst = cl.add_list(content, _hearing_list())
    heading, text, pages = (p["id"] for p in lst["parts"])
    item = cl.add_item(
        content,
        lst["id"],
        cl.ItemWrite(title=" Bundle ", values={heading: " Bundle ", text: "Read.", pages: [" 1 ", "", "2"]}),
    )
    assert (item["title"], item["values"]) == ("Bundle", {heading: "Bundle", text: "Read.", pages: ["1", "2"]})
    with pytest.raises(cl.ListError, match="already an item called"):
        cl.add_item(content, lst["id"], cl.ItemWrite(title="bundle"))
    with pytest.raises(cl.ListError, match="takes up to"):
        cl.add_item(content, lst["id"], cl.ItemWrite(title="Other", values={pages: "not lines"}))
    with pytest.raises(cl.ListError, match="does not have"):
        cl.add_item(content, lst["id"], cl.ItemWrite(title="Other", values={"nope": "x"}))
    with pytest.raises(cl.ListError, match="too long"):
        cl.add_item(content, lst["id"], cl.ItemWrite(title="Other", values={heading: "x" * (cl.MAX_SHORT_TEXT + 1)}))


def test_a_retired_item_is_no_longer_offered_but_can_still_be_printed():
    content: dict = {}
    lst = cl.add_list(content, _hearing_list())
    kept = cl.add_item(content, lst["id"], cl.ItemWrite(title="Kept"))
    gone = cl.add_item(content, lst["id"], cl.ItemWrite(title="Gone"))
    cl.update_item(content, lst["id"], gone["id"], cl.ItemWrite(title="Gone", retired=True))
    (own,) = cl.content_lists(content)
    assert [i.id for i in own.offered] == [kept["id"]]
    assert own.item(gone["id"]).retired


def test_what_a_change_to_an_item_leaves_out_stays_as_saved():
    content: dict = {}
    lst = cl.add_list(content, _hearing_list())
    _, text, _ = (p["id"] for p in lst["parts"])
    item = cl.add_item(content, lst["id"], cl.ItemWrite(title="Video", values={text: "By video."}))
    # Retired by its title alone: its wording stays, for the decisions that print it.
    retired = cl.update_item(content, lst["id"], item["id"], cl.ItemWrite(title="Video", retired=True))
    assert (retired["values"], retired["retired"]) == ({text: "By video."}, True)
    renamed = cl.update_item(content, lst["id"], item["id"], cl.ItemWrite(title="Video (CVP)"))
    assert (renamed["values"], renamed["retired"]) == ({text: "By video."}, True)
    # Values sent, even none, are what it holds.
    cleared = cl.update_item(content, lst["id"], item["id"], cl.ItemWrite(title="Video", values={}, retired=False))
    assert (cleared["values"], cleared["retired"]) == ({}, False)


def test_a_part_changes_kind_only_when_every_item_fits_it():
    content: dict = {}
    lst = cl.add_list(content, _hearing_list())
    _, text, pages = (p["id"] for p in lst["parts"])
    long = "x" * (cl.MAX_SHORT_TEXT + 1)
    item = cl.add_item(content, lst["id"], cl.ItemWrite(title="Bundle", values={text: long, pages: ["1", "2"]}))
    parts = [cl.PartWrite(id=p["id"], name=p["name"], kind=p["kind"]) for p in lst["parts"]]

    def kinds(**changes):
        return cl.ListWrite(
            name=lst["name"], parts=[p.model_copy(update={"kind": changes.get(p.id, p.kind)}) for p in parts]
        )

    # Its text is too long for short text: refused, and nothing changes.
    with pytest.raises(cl.ListError, match="“Bundle” cannot keep its wording .* too long"):
        cl.update_list(content, lst["id"], kinds(**{text: "short_text"}), parts_in_use=set())
    assert cl.content_lists(content)[0].item(item["id"]).values[text] == long
    # Lines become text, one per line, which fits.
    cl.update_list(content, lst["id"], kinds(**{pages: "long_text"}), parts_in_use=set())
    assert cl.content_lists(content)[0].item(item["id"]).values[pages] == "1\n2"
    # So the item can still be changed by its title alone.
    assert cl.update_item(content, lst["id"], item["id"], cl.ItemWrite(title="Bundle", retired=True))["retired"]


def test_items_are_ordered_only_as_a_whole():
    content: dict = {}
    lst = cl.add_list(content, _hearing_list())
    a, b = (cl.add_item(content, lst["id"], cl.ItemWrite(title=t))["id"] for t in ("A", "B"))
    cl.reorder_items(content, lst["id"], [b, a])
    assert [i["title"] for i in content["lists"][0]["items"]] == ["B", "A"]
    with pytest.raises(cl.ListError, match="have changed"):
        cl.reorder_items(content, lst["id"], [b])


def test_a_part_a_template_prints_keeps_its_kind_and_cannot_be_removed():
    content: dict = {}
    lst = cl.add_list(content, _hearing_list())
    heading, text, pages = lst["parts"]
    cl.add_item(content, lst["id"], cl.ItemWrite(title="X", values={heading["id"]: "H", pages["id"]: ["1", "2"]}))
    without_heading = cl.ListWrite(
        name="Renamed",
        parts=[
            cl.PartWrite(id=text["id"], name="Text", kind="long_text"),
            cl.PartWrite(id=pages["id"], name="Pages", kind="lines"),
        ],
    )
    with pytest.raises(cl.ListInUseError, match="cannot be removed"):
        cl.update_list(content, lst["id"], without_heading, parts_in_use={heading["id"]})
    heading_as_lines = cl.ListWrite(
        name="Renamed", parts=[cl.PartWrite(id=heading["id"], name="Heading", kind="lines")]
    )
    with pytest.raises(cl.ListInUseError, match="kind cannot change"):
        cl.update_list(content, lst["id"], heading_as_lines, parts_in_use={heading["id"]})
    # Not printed: the part goes, with its values; a changed kind keeps the value as it can.
    pages_as_text = cl.ListWrite(name="Renamed", parts=[cl.PartWrite(id=pages["id"], name="Pages", kind="long_text")])
    updated = cl.update_list(content, lst["id"], pages_as_text, parts_in_use=set())
    assert updated["name"] == "Renamed"
    assert updated["items"][0]["values"] == {pages["id"]: "1\n2"}


def test_a_list_kept_before_content_lists_is_changed_as_any_other():
    """Migration 0021's legal frameworks: renamed and deleted like a list the jurisdiction made."""
    content = {"lists": [{"id": cl.LEGAL_FRAMEWORKS, "name": "Legal frameworks", "parts": [], "items": []}]}
    cl.update_list(content, cl.LEGAL_FRAMEWORKS, cl.ListWrite(name="Statutes"), parts_in_use=set())
    assert [lst.name for lst in cl.content_lists(content)] == ["Statutes"]
    cl.delete_list(content, cl.LEGAL_FRAMEWORKS)
    assert cl.content_lists(content) == []
    with pytest.raises(cl.ListNotFoundError):
        cl.delete_list(content, "missing")


def test_a_stored_list_this_release_cannot_read_is_left_alone():
    content = {
        "lists": [
            {"id": "x"},
            {"id": "ok", "name": "OK", "parts": [{"id": "p", "name": "P", "tag": "P", "kind": "table"}]},
        ]
    }
    (ok,) = cl.content_lists(content)
    assert (ok.id, ok.parts) == ("ok", ())


# ---------------------------------------------------------------------------
# Wording an instance of the previous release saved the old way after 0021 ran
# ---------------------------------------------------------------------------


def _frameworks_list(*items: dict) -> dict:
    return {
        "id": "legal_frameworks",
        "name": "Legal frameworks",
        "parts": [
            {"id": "content", "name": "Content", "tag": "LegalFramework", "kind": "long_text"},
            {"id": "issues", "name": "Issues", "tag": "Issues", "kind": "lines"},
        ],
        "items": list(items),
    }


def test_wording_saved_the_old_way_meanwhile_is_added_to_its_list():
    """During a rolling deployment a pod of the previous release adds a legal framework the
    old way: it joins the list, which keeps its own items, and the old key goes."""
    kept = {
        "id": "refugee",
        "title": "Refugee Convention",
        "values": {"content": "Edited.", "issues": []},
        "retired": True,
    }
    content = {
        "lists": [_frameworks_list(kept)],
        "legal_frameworks": [
            {"id": "refugee", "title": "Refugee Convention", "content": "Old.", "issues": [], "rank": 1},
            {"id": "article8", "title": "Article 8 ECHR", "content": "Family life.", "issues": ["Proportionality"]},
        ],
    }
    before = repr(content)

    folded = cl.with_wording_kept_apart(content)
    assert set(folded) == {"lists"}
    (frameworks,) = folded["lists"]
    assert frameworks["items"] == [
        kept,  # its own copy wins
        {
            "id": "article8",
            "title": "Article 8 ECHR",
            "values": {"content": "Family life.", "issues": ["Proportionality"]},
            "retired": False,
        },
    ]
    assert repr(content) == before  # not changed in place
    assert [lst.id for lst in cl.content_lists(folded)] == ["legal_frameworks"]


def test_wording_saved_the_old_way_makes_its_list_when_there_is_none():
    content = {"lists": [{"id": "own", "name": "Hearing types", "parts": [], "items": []}], **KEPT_APART}
    folded = cl.with_wording_kept_apart(content)
    assert [(lst["id"], lst["name"]) for lst in folded["lists"]] == [
        ("own", "Hearing types"),
        ("legal_frameworks", "Legal frameworks"),
        ("hearing_types", "Hearing types (kept before content lists)"),
        ("anonymity", "Anonymity"),
    ]
    hearing = folded["lists"][2]["items"][0]
    assert hearing["values"] == {"hearing_title": "Remote hearing"}


def test_wording_saved_the_old_way_fits_the_parts_as_they_are_now():
    """A part removed since is left out; a part whose kind changed takes the value in it."""
    frameworks = _frameworks_list()
    frameworks["parts"] = [{"id": "issues", "name": "Issues", "tag": "Issues", "kind": "long_text"}]
    content = {
        "lists": [frameworks],
        "legal_frameworks": [{"id": "b", "title": "B", "content": "Gone.", "issues": ["One", "Two"]}],
    }
    (folded,) = cl.with_wording_kept_apart(content)["lists"]
    assert folded["items"][0]["values"] == {"issues": "One\nTwo"}


def test_content_without_wording_kept_apart_is_returned_as_it_is():
    content = {"lists": [_frameworks_list()]}
    assert cl.with_wording_kept_apart(content) is content

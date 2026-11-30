"""A document's type compared as the plugin compares it.

The plugin compares a type with ``==`` (common/utils.ts:334-338,
EntryManagerImpls.ts:437-447, LiveSyncLocalDB.ts:605). The expectations are
the engine's own answers, run on Node 26.13.1 over the same values: a string
is itself, an array is joined, an object is ``[object Object]``, a number and
a boolean are compared as numbers, and an object used as a primitive with a
member named ``toString`` that is no function is a TypeError.
"""
import math

import pytest

from livesync_format import is_note_document, is_note_metadata, legacy_body, type_is, type_text, unreadable_type
from revision_tree import RecordRefused, loose_equals


@pytest.mark.parametrize("value, other, equal", [
    (["plain"], "plain", True), ([["plain"]], "plain", True), (["notes"], "notes", True),
    ([None], "", True), ([1], "1", True), ([[]], "", True), ([1, 2], "1,2", True),
    (["a", ["b", ["c"]]], "a,b,c", True), ([{"valueOf": 1}], "[object Object]", True),
    ([None], "undefined", False), ([float("nan")], "NaN", True), ([True], "true", True),
    ("plain", "plain", True), ("Plain", "plain", False),
    (5, "plain", False), (5, "5", True), (None, "plain", False), (None, "null", False),
    (True, "1", True), (True, "true", False), (False, "0", True), (0, "", True),
    ("", "", True), ("", "plain", False), ("0", "0", True),
    ({}, "plain", False), ({}, "[object Object]", True), ({"valueOf": 1}, "[object Object]", True),
    ([{"join": 1}], "x", False), ([[]], "plain", False), (math.inf, "Infinity", True),
    (2 ** 60, str(2 ** 60), True), (2 ** 60 + 1, str(2 ** 60 + 1), True), (2 ** 60 + 1, str(2 ** 60), True),
    (-(2 ** 62), str(-(2 ** 62)), True), (10 ** 400, "Infinity", True),
])
def test_loose_equality_against_a_string(value, other, equal):
    assert loose_equals(value, other) is equal


@pytest.mark.parametrize("value", [{"toString": 1}, [{"toString": 1}], [[{"toString": 1}]]])
def test_an_object_used_as_a_primitive_with_to_string_is_a_type_error(value):
    # JSON can only make `toString` a non-function; using it is a TypeError on a device.
    with pytest.raises(RecordRefused) as refused:
        loose_equals(value, "plain")
    assert refused.value.reason == "type-error"


def test_the_type_gates_compare_loosely():
    doc = {"_id": "n.md", "type": ["plain"], "children": []}
    assert type_is(doc["type"], "plain", "newnote", "notes") and not type_is(doc["type"], "newnote")
    assert is_note_metadata(doc) and is_note_document(doc)
    assert type_text(doc["type"]) == "plain" and type_text(["notes"]) == "notes"
    assert type_text(None) == type_text(0) == type_text("") == ""
    assert legacy_body({"_id": "n.md", "type": [["notes"]], "data": "body"}) == "body"
    assert legacy_body({"_id": "n.md", "type": "plain", "data": "body"}) is None
    assert not is_note_document({"_id": "n.md", "type": {}, "children": []})
    assert not is_note_document({"_id": "n.md", "type": [{"join": 1}], "children": []})
    assert not unreadable_type(doc) and not unreadable_type({"_id": "n.md", "type": {}})


@pytest.mark.parametrize("kind", [{"toString": 1}, [{"toString": 1}], {"toString": None}])
def test_a_type_the_engine_cannot_compare_is_no_known_type_and_is_said_so(kind):
    doc = {"_id": "n.md", "type": kind, "children": []}
    assert unreadable_type(doc)
    # Nothing is admitted by a comparison the engine refuses; the operations refuse the document.
    assert not type_is(kind, "plain", "newnote", "notes") and not is_note_metadata(doc)

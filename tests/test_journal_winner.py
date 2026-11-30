"""The journal backend holds the revision a device holds.

``tests/fixtures/journal_winner_upstream.json.gz`` comes from
``scripts/extract_winner_vectors.mjs``. It receives every file through the
plugin's own decoder and selection functions (``journalRecords.ts``,
``journalReceive.ts``) and the published PouchDB 9.0.0 database: the IDB
adapter, the one devices default to, runs unmodified on a pinned
implementation of IndexedDB, so the order its transaction stores the records
of a batch in is its own; the unmodified memory adapter is run beside it as
a cross-check; the cases where it parts ways with IDB are recorded on the
case.

After every file, applied or refused, the store's winning revision, its
leaves in device order, its conflicts, the chain a device reports, the stored
body and whether the file applies at all must equal what the device holds. A
refused file leaves in the store exactly what a device committed before it
refused. The fixture also records the plugin's own write path over each
starting state and the platform's forgiving base64 decode.

Numbers are converted as the engine converts them: the fixture records
``Number`` and ``parseInt`` of a corpus of strings and every character
``Number`` trims, and whole files whose positions, hashes and number literals
are chosen around those conversions.
"""

import gzip
import json
import math
import re
import types
from pathlib import Path

import pytest

import storage_journal
from diagnostic_codes import DiagnosticCode
from journal_codec import deflate_journal, inflate_journal, parse_journal, serialize_journal
from revision_tree import _JS_WHITESPACE, _decode_base64, _parse_int, _string_number
from journal_store import JournalStore, _db_key, _js_truthy
from livesync_format import PATH_IDENTITY_LEGACY, chunk_id_for, path2id
from revision_tree import REVS_LIMIT, RecordRefused, collect_conflicts, collect_leaves, is_deleted, winning_rev
from storage_base import NoteNotFound, StorageError
from tests.test_storage_journal import write_backend

FIXTURE = json.loads(
    gzip.decompress((Path(__file__).parent / "fixtures/journal_winner_upstream.json.gz").read_bytes())
)
CASES = {case["name"]: case for case in FIXTURE["cases"]}
# A served body the store refused to hand out.
REFUSED = object()


def views(case):
    return [observed for file_views in case["views"] for observed in file_views]


# Devices accept these into a tree whose behaviour then depends on the
# JavaScript engine and the adapter; the peer refuses them (docs/peer-limitations.md).
# Both adapters store a tree as JSON, where a position that is not finite becomes
# null; the observation marks such a view. The stored position cannot be told from
# Infinity or NaN through JSON; unit tests cover both refusals.
ENGINE_DEFINED = {"empty-ids": "missing-revision-id"}
ENGINE_DEFINED.update(dict.fromkeys(
    (case["name"] for case in FIXTURE["cases"] if any(view.get("unbounded") for view in views(case))),
    "non-finite-number"))


def as_doubles(value):
    """A body's numbers as the engine holds them, over a stack of its own.

    A double JSON cannot carry is spelled as the fixture spells it. An integer
    beyond double precision is rounded, as a device holds it; the fixture keeps
    the integer spelling of that double.
    """
    if not isinstance(value, (dict, list)):
        return _as_double(value)
    root = {} if isinstance(value, dict) else [None] * len(value)
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, item in items:
            if isinstance(item, (dict, list)):
                clone = {} if isinstance(item, dict) else [None] * len(item)
                target[key] = clone
                stack.append((item, clone))
            else:
                target[key] = _as_double(item)
    return root


def _as_double(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else "-Infinity" if value < 0 else "Infinity"
    if isinstance(value, int) and not -2**53 <= value <= 2**53:
        return float(value)
    return value


def as_converted(spelled):
    """A number of the fixture, or the double its spelling stands for."""
    if isinstance(spelled, str):
        return {"NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf, "-0": -0.0}[spelled]
    return float(spelled)


def same_double(actual, expected):
    if math.isnan(expected):
        return math.isnan(actual)
    return actual == expected and math.copysign(1, actual) == math.copysign(1, expected)


def spellings(value):
    """The doubles of a recorded body that JSON could not carry, in order."""
    if value in ("Infinity", "-Infinity"):
        return [value]
    if isinstance(value, (list, dict)):
        entries = value.values() if isinstance(value, dict) else value
        return [spelling for entry in entries for spelling in spellings(entry)]
    return []


def same_double(actual, expected):
    if math.isnan(expected):
        return math.isnan(actual)
    return actual == expected and math.copysign(1, actual) == math.copysign(1, expected)


def file_name(index):
    return f"170000{index:09d}-docs.jsonl.gz"


def replay(store, index, records):
    """Apply one file as the backend does: through the peer's own decoder.

    ``records`` is a list of records, written as JSON lines, or the frames of
    a file as text when a case exercises the compact chunk records.
    """
    frames = records if isinstance(records, str) else "".join(json.dumps(record) + "\n" for record in records)
    journal = parse_journal(frames.encode("utf-8"), name=file_name(index))
    store.apply_journal(file_name(index), journal.chunks, journal.docs, records=journal.records)


def path_readable(doc):
    """Whether the plugin's path read returns a document for this body
    (getDBEntryMetaByPath): nothing for a leaf or a type it does not know."""
    kind = doc.get("type")
    return not _js_truthy(kind) or kind in ("notes", "newnote", "plain")


def without_flag(doc):
    return {key: value for key, value in doc.items() if key != "_deleted"}


def assert_holds(store, observed):
    """The store's tree and bodies equal one observation of the device."""
    doc_id = observed["id"]
    tree = store._tree(doc_id)
    if observed.get("tree", "present") is None:
        assert tree is None
        assert store.winner(doc_id) is None and store.leaves(doc_id) == []
        return
    assert tree is not None, doc_id
    winner = winning_rev(tree)
    assert winner == observed["winner"]
    # Only a device holds a position that is not finite (ENGINE_DEFINED above).
    assert observed["unbounded"] is False, doc_id
    # isDeleted answers undefined for a hash the revision does not name.
    assert is_deleted(tree, winner) == observed.get("deleted", False)
    assert [list(leaf) for leaf in collect_leaves(tree)] == observed["leaves"]
    assert collect_conflicts(tree) == observed["conflicts"]
    # What the adapter kept for the winner, its name and its deletion flag, is what
    # allDocs answers; neither is read from the stored tree.
    assert store._kept(doc_id, tree) == (observed["all"]["rev"], observed["all"]["deleted"])
    # A leaf's body is read as the IndexedDB adapter reads any body: its _rev
    # is decoded off the slot's key, and a leaf without a stored body keeps the
    # tree's name.
    def reported(name):
        stored = store._body(doc_id, name)
        return name if stored is None else stored["_rev"]

    def flag(name, deleted):
        # A leaf's body keeps the flag it was stored with, as a device stores it:
        # over a shared slot that is another document's.
        stored = store._body(doc_id, name)
        return bool(deleted or (stored is not None and stored.get("_deleted")))

    assert [(leaf["_rev"], bool(leaf.get("_deleted"))) for leaf in store.leaves(doc_id)] == [
        (reported(name), flag(name, deleted)) for name, deleted in observed["leaves"]]
    assert [leaf["_rev"] for leaf in store.conflicts(doc_id)] == [reported(name) for name in observed["conflicts"]]
    # The plugin's deleter, and its legacy write, read the base with a raw get, which never
    # reads the tree: the slot's body, with the identity and the flags it was stored with, or
    # missing.
    try:
        raw = store.raw_get(doc_id)
    except ValueError:
        raw = REFUSED
    plain = observed["plain"]
    if "error" in plain:
        assert raw is None, (doc_id, plain)
    else:
        assert raw is not None and (raw["_id"], raw["_rev"], raw.get("_deleted") is True) == (
            plain["id"], plain["rev"], plain["deleted"]), doc_id
    # A case may record which revision of the tree still has a body: a merge stems a
    # revision away from one path while a shorter path keeps it, and the adapter
    # compacts only what no path keeps.
    for rev, present in observed.get("slots", {}).items():
        assert (store._body(doc_id, rev) is not None) == present, (doc_id, rev)
    # The plugin's own path read of the document, executed as pinned: the body stored
    # under the name the listing gives, read by that name, its deletion from its own
    # flags and from the stored tree over that revision. It asks for no chain.
    body = store.winner(doc_id)
    service, served = observed["service"], observed["served"]
    if service is False:
        assert body is None or not path_readable(body), (doc_id, body)
    else:
        assert body is not None and path_readable(body), doc_id
        assert (body["_id"], body["_rev"]) == (service["id"], service["rev"]), doc_id
        assert (_js_truthy(body.get("_deleted")) or _js_truthy(body.get("deleted"))) is service["deleted"], doc_id
        assert without_flag(as_doubles(body)) == without_flag(as_doubles(served["body"])), doc_id
    # A get with the chain, where the tree names the revision: the same document, with
    # the chain the device reports for it.
    read = observed["read"]
    if "rev" in read:
        assert body is not None and without_flag(as_doubles(body)) == without_flag(as_doubles(read["body"]))
        assert (body["_rev"], body["_id"]) == (read["rev"], read["body"]["_id"])
        assert store.revision_chain(doc_id, body["_rev"]) == read["revisions"]


@pytest.mark.parametrize("name", [case["name"] for case in FIXTURE["cases"] if case["name"] not in ENGINE_DEFINED],
                         ids=str)
def test_store_holds_what_the_device_holds_after_each_file(name, tmp_path):
    case = CASES[name]
    store = JournalStore(tmp_path / "state", PATH_IDENTITY_LEGACY)
    try:
        assert len(case["views"]) == len(case["files"])
        for index, file in enumerate(case["files"]):
            if file["outcome"] == "parse":
                # The plugin's decoder refuses the file; so does the peer's codec.
                with pytest.raises(ValueError) as refused:
                    replay(store, index, file["records"])
                assert not isinstance(refused.value, RecordRefused)
            elif file["outcome"] is not None:
                with pytest.raises(RecordRefused) as refused:
                    replay(store, index, file["records"])
                assert refused.value.stage == file["outcome"]
                assert not store.processed(file_name(index))
            else:
                replay(store, index, file["records"])
                assert store.processed(file_name(index))
            for observed in case["views"][index]:
                assert_holds(store, observed)
    finally:
        store.close()


@pytest.mark.parametrize("name", sorted(ENGINE_DEFINED))
def test_refuses_what_a_device_holds_as_engine_defined(name, tmp_path):
    case = CASES[name]
    assert [file["outcome"] for file in case["files"]] == [None]
    store = JournalStore(tmp_path / "state", PATH_IDENTITY_LEGACY)
    try:
        with pytest.raises(RecordRefused) as refused:
            replay(store, 0, case["files"][0]["records"])
        assert refused.value.reason == ENGINE_DEFINED[name]
        # The refusal precedes the metadata batch: what a device committed before it
        # stays, the document it holds at such a position is not written at all.
        assert refused.value.stage == "metadata-write"
        for observed in case["views"][0]:
            if observed.get("unbounded") or ENGINE_DEFINED[name] == "missing-revision-id":
                assert store._tree(observed["id"]) is None and store.winner(observed["id"]) is None
            else:
                assert_holds(store, observed)
        assert not store.processed(file_name(0))
    finally:
        store.close()


def test_engine_defined_positions_come_in_every_numeric_spelling():
    assert ENGINE_DEFINED["missing-start"] == "non-finite-number"
    # The third-round review's cases are held by a device at their converted positions.
    assert "start-negative" in CASES and "start-thin-spaces" in CASES
    assert not (set(ENGINE_DEFINED) & {"start-negative", "start-thin-spaces"})
    assert [view["winner"] for view in CASES["start-negative"]["views"][0]] == ["-2-x"]
    assert [view["winner"] for view in CASES["start-thin-spaces"]["views"][0]] == ["2-x"]
    assert {kind for kind in ENGINE_DEFINED if kind.startswith("start-")} >= {
        "start-overflow", "start-negative-overflow", "start-radix-overflow", "start-binary-overflow",
        "start-infinity", "start-digits-overflow", "start-nan"}


def test_the_trimmed_characters_are_those_of_the_engine():
    # Number(ch + '1' + ch) is 1 for exactly these code points of the engine.
    assert [ord(char) for char in _JS_WHITESPACE] == FIXTURE["whitespace"] == [
        0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680, *range(0x2000, 0x200B),
        0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF]


def test_number_strings_convert_as_the_engine_converts_them():
    assert len(FIXTURE["numbers"]) >= 2000
    wrong = []
    for vector in FIXTURE["numbers"]:
        for function, key in ((_string_number, "number"), (_parse_int, "parseInt")):
            if not same_double(function(vector["text"]), as_converted(vector[key])):
                wrong.append((key, vector))
    assert wrong == []


def test_the_level_adapter_parts_ways_only_where_recorded():
    # The level core stores a body as JSON, where a number beyond every double
    # is null; IDB keeps it. In a chunk body the revision is the same on both,
    # since the hash is taken over JSON.stringify's spelling before storage. The
    # level core also stores a body by sequence and never decodes a revision off
    # a key, so it reads a revision that holds a colon where IDB cannot, and
    # two documents never share a slot there. Over a revision-deleted leaf whose
    # hash is the string "null" beside a live one whose hash is a number beyond
    # every double, the level core's JSON names the live leaf deleted as well;
    # over a revision-deleted winner whose name holds a colon, the plugin's path
    # read takes the body the level core read back by that name, where the IDB
    # adapter read a revision off the key that is not the name, and answers absent.
    assert [case["name"] for case in FIXTURE["cases"] if "level" in case] == [
        "level-ignored-kept-revision",
        "rev-colon", "rev-colon-then-child", "rev-colon-own-only", "rev-colon-hash-only",
        "rev-double-colon", "rev-colon-only", "rev-two-colons", "rev-colon-deleted",
        "rev-colon-logical-delete",
        "slot-collision", "slot-collision-reverse", "slot-collision-two-files",
        "slot-collision-two-files-reverse", "slot-collision-replayed", "slot-collision-stemmed",
        "slot-collision-stemmed-reverse", "slot-collision-deep", "slot-collision-deep-reverse",
        "slot-collision-deep-files", "slot-collision-tombstone-batch",
        "slot-collision-tombstone-batch-attachment", "slot-collision-tombstone-files",
        "slot-collision-tombstone-files-attachment", "slot-collision-tombstone-replay",
        "slot-collision-tombstone-replay-attachment", "slot-collision-tombstone-reverse",
        "slot-collision-tombstone-reverse-attachment", "slot-collision-named-tombstone",
        "slot-collision-groups", "slot-collision-groups-first-attachment",
        "slot-collision-groups-both-attachment", "slot-collision-groups-compaction",
        "slot-collision-groups-compaction-attachment", "slot-collision-groups-live",
        "slot-collision-groups-taken", "attachment-mapping-accumulates",
        "attachment-compaction-order",
        "chunk-nonfinite-hash", "chunk-nonfinite-hash-negative", "chunk-nonfinite-hash-array",
        "chunk-nonfinite-hash-object", "chunk-nonfinite-hash-many-digits",
        "number-integer-overflow", "number-integer-overflow-short",
        "number-negative-integer-overflow-short", "number-negative-integer-overflow",
        "number-exponent-overflow", "number-negative-exponent-overflow", "number-nested-overflow",
        "nonfinite-hash-and-null-tombstone",
            "decoded-astral", "decoded-two-astral", "decoded-lone-unit", "decoded-plane-unit",
            "decoded-astral-after", "proto-attachments-absent-stub",
        "proto-attachments-absent-stub-deleted", "proto-attachments-logical-deletion", "messy-45", "messy-50"]
    # Every other case, refused files included: the unmodified memory adapter holds the same.
    assert len(FIXTURE["cases"]) == 690
    # A revision hash beyond every double. Its name is spelled while the batch runs; the tree
    # is stored as JSON, where the number is null, and the winner is named from the stored
    # tree afterwards. A raw get finds the body by the stored name, a read with the chain
    # cannot name it, and a later record whose chain spells the number attaches above it.
    held = {case["name"]: [view[0] for view in case["views"]] for case in FIXTURE["cases"]
            if case["name"].startswith("nonfinite-hash")}
    assert {name: [view["winner"] for view in views] for name, views in held.items()} == {
        "nonfinite-hash-array": ["1-"], "nonfinite-hash-number": ["1-null"],
        "nonfinite-hash-supplied": ["1-null"],
        "nonfinite-hash-number-then-child": ["1-null", "2-y"],
        "nonfinite-hash-array-then-child": ["1-", "2-y"],
        "nonfinite-hash-and-sibling": ["2-5"],
        "nonfinite-hash-and-null-tombstone": ["1-null"],
        "nonfinite-hash-and-infinity-tombstone": ["1-null"]}
    assert held["nonfinite-hash-array"][0]["plain"] == {"id": "n", "rev": "1-Infinity", "deleted": False}
    assert held["nonfinite-hash-array"][0]["read"] == {"error": "invalid rev tree"}
    assert held["nonfinite-hash-supplied"][0]["plain"] == {"error": "missing"}
    assert held["nonfinite-hash-number-then-child"][1]["read"]["revisions"] == {"start": 2, "ids": ["y", None]}
    assert held["nonfinite-hash-array-then-child"][1]["read"]["revisions"] == {"start": 2, "ids": ["y", [None]]}
    assert held["nonfinite-hash-array-then-child"][1]["conflicts"] == ["1-"]
    # A revision-deleted leaf whose hash is null in the stored tree is not reported deleted:
    # a device names a revision by a string. A raw get hands the plugin its body, and the
    # write goes over it as over a live one.
    tombstone = next(entry for entry in FIXTURE["writes"] if entry["name"] == "nonfinite-hash-tombstone")["idb"]["save"]
    assert tombstone["base"] == {"id": "n.md", "rev": "1-Infinity"}
    assert (tombstone["value"]["ancestors"], tombstone["value"]["conflicts"]) == (["Infinity"], [])
    # A number beyond every double beside a revision-deleted leaf whose hash is the string
    # "null": both leaves are named 1-null in the stored tree. A plain get answers deleted; the
    # listing keeps the first name with "not deleted", the flag the adapter kept in memory; a
    # write that names no revision is not one over a deleted document for that flag, has no
    # revision to descend from and conflicts (IDB). Both leaves beyond every double, one of
    # them deleted: the merge keeps one leaf, not deleted.
    both = held["nonfinite-hash-and-infinity-tombstone"][0]
    assert (both["winner"], both["all"], both["plain"], both["leaves"], both["read"]) == (
        "1-null", {"rev": "1-Infinity", "deleted": False}, {"id": "n", "rev": "1-Infinity", "deleted": False},
        [["1-null", False]], {"error": "invalid rev tree"})
    mixed = held["nonfinite-hash-and-null-tombstone"][0]
    assert (mixed["winner"], mixed["deleted"], mixed["all"], mixed["plain"], mixed["leaves"]) == (
        "1-null", True, {"rev": "1-Infinity", "deleted": False}, {"error": "deleted"},
        [["1-null", False], ["1-null", True]])
    # A file saved over it names the revision the path read gave, `1-Infinity`, and the put
    # with force attaches the new revision as a root above its hash, the leaves there staying
    # as conflicts; a put that names no revision, the raw get's base here, conflicts.
    mixed_write = next(entry for entry in FIXTURE["writes"]
                      if entry["name"] == "nonfinite-hash-and-null-tombstone")["idb"]["save"]
    assert (mixed_write["base"], mixed_write["value"]["ok"], mixed_write["value"]["ancestors"],
            mixed_write["value"]["conflicts"]) == ({"id": "n.md", "rev": "1-Infinity"}, True, ["Infinity"], ["1-null"])
    assert (held["nonfinite-hash-and-sibling"][0]["all"]) == {"rev": "2-Infinity", "deleted": False}
    # Beside a numeric leaf of its position, in one batch: the winner is named in memory, where
    # Infinity is not below 5, and again from the stored tree, where null is below 5. A plain
    # get serves the leaf named first, and the tree names the other as the winner.
    sibling = held["nonfinite-hash-and-sibling"][0]
    assert (sibling["plain"], sibling["winner"], sibling["conflicts"], sibling.get("deleted")) == (
        {"id": "n", "rev": "2-Infinity", "deleted": False}, "2-5", ["2-null"], None)


@pytest.mark.parametrize("name", ["number-integer-overflow", "number-integer-overflow-short",
                                  "number-negative-integer-overflow-short", "number-negative-integer-overflow",
                                  "number-exponent-overflow", "number-negative-exponent-overflow",
                                  "number-nested-overflow", "chunk-nonfinite-hash",
                                  "chunk-nonfinite-hash-negative", "chunk-nonfinite-hash-array",
                                  "chunk-nonfinite-hash-object", "chunk-nonfinite-hash-many-digits"])
def test_a_number_beyond_every_double_is_held_as_indexeddb_holds_it(name, tmp_path):
    # The level adapter stores a document body as JSON, where such a number is
    # null; the IndexedDB adapter keeps it, and so does the store.
    case = CASES[name]
    store = JournalStore(tmp_path / "state", PATH_IDENTITY_LEGACY)
    try:
        replay(store, 0, case["files"][0]["records"])
        assert store.processed(file_name(0))
        assert_holds(store, case["views"][0][0])
        device = case["views"][0][0]["read"]["body"]
        level = case["level"]["view"][0]["read"]["body"]
        assert spellings(device) and not spellings(level)
    finally:
        store.close()


def test_recorded_divergence_is_a_repeated_malformed_revision(tmp_path):
    # The level and IndexedDB adapters ignore a record whose revision already
    # has a stored body although the tree does not name it: "null-b" cannot be
    # found by revExists. IDB, the adapter devices default to, merges it again
    # and the tombstone turns live. The peer follows IDB.
    case = CASES["level-ignored-kept-revision"]
    assert case["level"]["file"] == 1 and case["level"]["view"][0]["deleted"] is True
    store = JournalStore(tmp_path / "state", PATH_IDENTITY_LEGACY)
    try:
        replay(store, 0, case["files"][0]["records"])
        assert_holds(store, case["views"][0][0])
        replay(store, 1, case["files"][1]["records"])
        assert_holds(store, case["views"][1][0])
        assert is_deleted(store._tree("n"), winning_rev(store._tree("n"))) is False
    finally:
        store.close()


def test_fixture_receives_through_the_published_database():
    assert FIXTURE["commonlib"] == "484c164450d61deb2e301582b60cb9b5f9fa977f"
    assert [source["path"] for source in FIXTURE["plugin_source"]] == [
        "src/replication/journal/journalReceive.ts", "src/replication/journal/journalRecords.ts"]
    assert len(FIXTURE["dependencies"]) == 64
    assert all(entry["integrity"].startswith("sha512-") and len(entry["archive_sha256"]) == 64
               for entry in FIXTURE["dependencies"])
    assert set(FIXTURE["adapters"]) == {
        "pouchdb-adapter-idb", "pouchdb-adapter-indexeddb", "pouchdb-adapter-memory"}
    # The IDB adapter runs unmodified on one implementation of IndexedDB, pinned beside the
    # plugin's lockfile and verified the same way.
    assert FIXTURE["indexeddb"] == {
        "package": "fake-indexeddb", "version": "6.2.8",
        "url": "https://registry.npmjs.org/fake-indexeddb/-/fake-indexeddb-6.2.8.tgz",
        "integrity": "sha512-mpVW/HLUqwKXJ6F/s0hMgdK1eQfM4ncTHDioNGHWL0WKV3VcZCoZq1NKgboBbAge07aRCO7L48yziKssL59XEQ==",
        "archive_sha256": "fa32bf22123fa975860ed79fdc794ce26be236d3aec4fda59173ed7dbf934dce"}
    assert REVS_LIMIT == 100
    files = [file for case in FIXTURE["cases"] for file in case["files"]]
    observed = [view for case in FIXTURE["cases"] for view in case["views"] for view in view]
    assert len(files) >= 1110
    assert {file["outcome"] for file in files if file["outcome"]} == {
        "parse", "chunk-write", "metadata-selection", "metadata-write"}
    assert sum(file["outcome"] is not None for file in files) >= 95
    # Compact chunk records are documents of the chunk batch, trees included.
    compact = [case for case in FIXTURE["cases"] if case["name"].startswith("compact-")
               or case["name"] in ("full-then-compact", "full-compact-same")]
    assert len(compact) == 10
    assert {file["outcome"] for case in compact for file in case["files"]} == {None, "chunk-write"}
    assert all(any(view["id"].startswith("h:") and view.get("winner", "").startswith("1-")
                   for view in case["views"][-1]) for case in compact)
    assert len(ENGINE_DEFINED) >= 25
    # Every refused file is followed by the device's state, chunk batch included.
    assert sum(case["views"][-1] is not None and case["files"][len(case["views"]) - 1]["outcome"] is not None
               for case in FIXTURE["cases"]) >= 50
    assert sum(view.get("deleted") is True for view in observed) >= 100
    assert sum(bool(view["conflicts"]) for view in observed if "conflicts" in view) >= 500
    records = [record for file in files if isinstance(file["records"], list) for record in file["records"]]
    assert sum(record.get("_deleted") is True for record in records) >= 200
    assert len(FIXTURE["base64"]) == 34 and sum(vector["ok"] for vector in FIXTURE["base64"]) == 18
    assert [entry["name"] for entry in FIXTURE["writes"]] == [
        "absent", "live", "logical-deletion", "revision-tombstone", "untyped", "conflicted",
        "tombstone-above-deletion", "colon-revision", "colon-revision-unknown-type", "slot-collision", "slot-collision-ctime",
        "ordinary-field", "ordinary-overflow-field", "slot-collision-groups",
        "repeated-hash-chain", "repeated-hash-ancestors", "branch-shared-base",
        "branch-shared-base-two-roots", "branch-shared-base-live", "slot-collision-deep",
        "slot-collision-named-tombstone", "slot-collision-tombstone", "numeric-hash",
        "missing-body", "padded-tombstone", "colon-tombstone", "missing-tombstone",
        "tombstone-without-children", "tombstone-undecodable-chunk", "tombstone-missing-chunk",
        "tombstone-eden-chunk", "tombstone-eden-null", "tombstone-eden-array-null",
        "tombstone-legacy-eden-null", "tombstone-untyped-eden-null", "logical-deletion-eden-null",
        "tombstone-eden-astral", "logical-deletion-eden-astral",
        "logical-deletion-proto-eden-array", "logical-deletion-proto-eden-null",
        "logical-deletion-proto-eden-null-legacy", "logical-deletion-proto-eden-null-untyped",
        "logical-deletion-proto-eden-null-beside-x", "logical-deletion-proto-eden-object",
        "tombstone-proto-eden-array", "tombstone-proto-eden-null", "logical-deletion-proto-attachments",
        "tombstone-encrypted-then-missing-chunk",
        "legacy-deleted-without-data",
        "deleted-unknown-type", "tombstone-unknown-type", "deleted-unknown-type-children",
        "tombstone-unknown-type-children", "deleted-leaf-type", "tombstone-leaf-type",
        "deleted-leaf-type-children", "tombstone-leaf-type-children", "legacy-live", "plain-array-type",
        "plain-nested-array-type", "plain-array-type-tombstone", "notes-array-type", "notes-array-type-deleted",
        "object-type", "object-type-tombstone", "unreadable-type", "unreadable-type-deleted",
        "unreadable-type-tombstone", "unreadable-colon-tombstone", "high-root",
        "high-root-tombstone", "zero-root", "zero-root-tombstone", "zero-deep", "double-limit",
        "double-limit-chain", "double-limit-tombstone", "exponent-generation", "exponent-tombstone",
        "exponent-tombstone-chain", "double-edge", "double-edge-chain", "double-edge-tombstone",
        "tie-below-every-uuid", "tie-inside-the-uuids", "tie-at-the-greatest-uuid",
        "nonfinite-hash-array", "nonfinite-hash-number", "nonfinite-hash-supplied",
        "nonfinite-hash-tombstone", "nonfinite-hash-and-null-tombstone"]
    for entry in FIXTURE["writes"]:
        for attempt in (*entry["idb"].values(), *entry["level"].values()):
            assert attempt["base"] is None or set(attempt["base"]) == {"id", "rev"}
            if "unsettled" in attempt:
                # The published database threw inside the put and never answered.
                assert set(attempt) == {"base", "unsettled", "uncaught"}
                assert attempt["unsettled"] is True and attempt["uncaught"]
                continue
            if "rejected" in attempt:
                # The plugin's own read or deleter failed before any put: over a type
                # the engine cannot compare.
                assert set(attempt) == {"base", "rejected"}
                continue
            result = attempt["value"]
            # The plugin's own writer or deleter hands the put a document and it is kept
            # whole; where the plugin writes nothing for the state there is none, and
            # nothing was named either.
            expected = {"ok", "status", "error", "id", "written", "generation", "ancestors",
                        "conflicts", "after", "replayed", "document"}
            if result["error"] == "missing":
                assert result["document"] is None
            else:
                assert "_id" in result["document"]
            if result["ok"]:
                expected.add("ids")
            assert set(result) == expected
            assert result["ok"] == (result["generation"] is not None)
            assert result["ok"] or result["after"] is None and result["replayed"] is None
            if result["ok"]:
                named = result["ids"]
                assert set(named) == {"distinct", "uuid4", "hashed"}
                # Over a base a raw get handed, the put names the revision by a uuid: another
                # one each time, each spelled with its version and variant. Without a revision
                # PouchDB hashes the document: the same document, the same id.
                if named["hashed"]:
                    assert named["distinct"] == 1
                else:
                    assert (named["distinct"], named["uuid4"]) == (3, True)
            for held in result["replayed"] or []:
                assert set(held) == {"conflicts", "after", "serves"}
                assert held["serves"] in ("written", "other", "deleted", "missing")
    # The revision written ranks with another leaf by its id in three states: below every uuid a
    # device can name, so the write always wins there; among them, where either can win; and
    # above a uuid with its variant one character early and below the greatest one, where only
    # the greatest uuid wins. Both orders are recorded where both can happen, and what the
    # writing database holds is recorded for the lowest order, a draw above it being drawn again.
    assert [(entry["name"], op, len(value["replayed"])) for entry in FIXTURE["writes"]
            for op in ("save", "delete")
            if (value := entry["idb"][op].get("value")) and value["replayed"] and len(value["replayed"]) > 1] == [
        ("tie-inside-the-uuids", "save", 2), ("tie-at-the-greatest-uuid", "save", 2)]
    for name in ("tie-inside-the-uuids", "tie-at-the-greatest-uuid"):
        tied = next(entry for entry in FIXTURE["writes"] if entry["name"] == name)["idb"]["save"]["value"]
        assert tied["conflicts"] == ["<the revision written>"] and tied["after"]["id"] != "n.md"
        assert [held["serves"] for held in tied["replayed"]] == ["written", "other"]
    below = next(entry for entry in FIXTURE["writes"] if entry["name"] == "tie-below-every-uuid")["idb"]["save"]["value"]
    assert below["replayed"] == [{"conflicts": ["5-00000000000030000000000000000000:4-b"],
                                  "after": {"id": "n.md", "deleted": False}, "serves": "written"}]
    # A save without a revision — a new note, one over a deleted entry whose content did not
    # read, or one over a deleted document where the adapter's path read answered nothing — has
    # PouchDB hash the document; every other names the revision by a uuid. A save over a revision
    # tombstone carries the tombstone's revision, where the base a raw get gives named none.
    # The content of a deleted entry reads as the plugin reads it: its children are spread, and
    # its chunks are taken as stored — one held with data that does not decode reads, a missing
    # one does not.
    hashed_writes = {"idb": ["absent", "colon-tombstone", "missing-tombstone", "tombstone-without-children",
                             "tombstone-missing-chunk", "tombstone-eden-null", "tombstone-eden-array-null",
                             "tombstone-legacy-eden-null", "tombstone-untyped-eden-null",
                             "tombstone-proto-eden-array", "tombstone-encrypted-then-missing-chunk",
                             "tombstone-unknown-type", "tombstone-unknown-type-children",
                             "tombstone-leaf-type", "tombstone-leaf-type-children",
                             "object-type-tombstone", "unreadable-colon-tombstone", "double-limit-tombstone"],
                     "level": ["absent", "missing-tombstone", "tombstone-without-children",
                               "tombstone-missing-chunk", "tombstone-eden-null", "tombstone-eden-array-null",
                               "tombstone-legacy-eden-null", "tombstone-untyped-eden-null",
                               "tombstone-proto-eden-array", "tombstone-encrypted-then-missing-chunk",
                               "tombstone-unknown-type", "tombstone-unknown-type-children",
                               "tombstone-leaf-type", "tombstone-leaf-type-children",
                               "object-type-tombstone", "double-limit-tombstone"]}
    # The content of a deleted entry reads as the plugin reads it: its children are spread, its
    # chunks of eden are taken first, and its other chunks are taken as stored — one held with
    # data that does not decode reads, a missing one after a held one does not; a legacy note
    # reads whatever it holds. A leaf or a type the plugin does not know is no entry for its
    # path read, and an entry whose content does not read is no base either: the save names
    # no revision of its own there, and the plugin's writer writes with the one a raw get
    # supplies, as a legacy store does — over a document the adapter does not keep deleted —
    # and without one over a revision tombstone.
    saves = {entry["name"]: entry["idb"]["save"] for entry in FIXTURE["writes"]}
    named = {"id": "n.md", "rev": "2-b"}
    assert [(saves[name]["base"], saves[name]["value"]["ok"]) for name in (
        "tombstone-without-children", "tombstone-undecodable-chunk", "tombstone-missing-chunk",
        "tombstone-eden-chunk", "tombstone-eden-null", "tombstone-eden-array-null",
        "tombstone-legacy-eden-null", "tombstone-untyped-eden-null", "logical-deletion-eden-null",
        "tombstone-eden-astral", "logical-deletion-eden-astral", "tombstone-encrypted-then-missing-chunk",
        "legacy-deleted-without-data", "deleted-unknown-type", "tombstone-unknown-type",
        "deleted-leaf-type", "tombstone-leaf-type", "deleted-leaf-type-children", "tombstone-leaf-type-children",
        "deleted-unknown-type-children", "tombstone-unknown-type-children")] == [
        (None, True), (named, True), (None, True), (named, True), (None, True), (None, True), (None, True),
        (None, True), (None, True), (named, True), (named, True), (None, True), (named, True),
        (None, True), (None, True), (None, True), (None, True), (None, True), (None, True), (None, True), (None, True)]
    # Over an entry the path read does not serve as a base and a raw get does, the plugin's
    # writer names the new revision under that one: its child, named by a uuid.
    for name in ("logical-deletion-eden-null", "logical-deletion-proto-eden-array",
                 "deleted-unknown-type", "deleted-leaf-type", "deleted-unknown-type-children",
                 "deleted-leaf-type-children"):
        assert (saves[name]["value"]["document"]["_rev"], saves[name]["value"]["ids"]["hashed"]) == ("2-b", False)
    # Over a revision tombstone of such a type a raw get reports the document missing: the
    # plugin hands the put no revision, and PouchDB hashes the document.
    for name in ("tombstone-unknown-type", "tombstone-leaf-type", "tombstone-unknown-type-children",
                 "tombstone-leaf-type-children"):
        assert "_rev" not in saves[name]["value"]["document"] and saves[name]["value"]["ids"]["hashed"] is True
    for adapter in ("idb", "level"):
        assert [(entry["name"], op) for entry in FIXTURE["writes"] for op in ("save", "delete")
                if (value := entry[adapter][op].get("value")) and value["ok"] and value["ids"]["hashed"]] == [
            (name, "save") for name in hashed_writes[adapter]]
        assert all(value["ids"]["distinct"] == 3 and value["ids"]["uuid4"] and not value["ids"]["hashed"]
                   for entry in FIXTURE["writes"] for op in ("save", "delete")
                   if (value := entry[adapter][op].get("value")) and value["ok"]
                   and entry["name"] not in hashed_writes[adapter])
    # A digest may happen to be spelled like a uuid; only a uuid always is, over three puts.
    # No document the plugin hands over these states has a digest so spelled.
    assert [(entry["name"], op) for entry in FIXTURE["writes"] for op in ("save", "delete")
            if (value := entry["idb"][op].get("value")) and value["ok"] and value["ids"]["hashed"]
            and value["ids"]["uuid4"]] == []
    # Both adapters agree on every starting state but where the IDB adapter decodes the
    # revision off the slot's key and the level core does not, where the database throws:
    # IDB answers with an error, the level core never answers, and where a revision-deleted
    # leaf whose hash is the string "null" lies beside a live one whose hash is a number
    # beyond every double: the level core keeps a body as JSON, its raw get hands the base
    # of the legacy write and that goes over it, where IDB's conflicts. A save over a
    # revision-deleted winner whose name holds a colon carries the revision on the level
    # core, which read it back, and names none on IDB.
    assert [entry["name"] for entry in FIXTURE["writes"] if entry["idb"] != entry["level"]] == [
        "colon-revision", "colon-revision-unknown-type", "slot-collision", "slot-collision-ctime",
        "slot-collision-deep", "slot-collision-named-tombstone",
        "slot-collision-tombstone", "colon-tombstone", "unreadable-colon-tombstone", "exponent-tombstone",
        "exponent-tombstone-chain", "tie-below-every-uuid", "tie-inside-the-uuids", "tie-at-the-greatest-uuid",
        "nonfinite-hash-and-null-tombstone"]
    assert [(entry["name"], op) for entry in FIXTURE["writes"] for op in ("save", "delete")
            if entry["idb"][op].get("value") and entry["idb"][op]["value"]["status"] == 500
            and entry["level"][op].get("unsettled") is True] == [
        ("exponent-tombstone", "save"), ("exponent-tombstone-chain", "save")]
    # Bases no raw get hands, given to the put directly: core refuses a revision whose
    # generation prints with an exponent, and at 2^53 the next generation is the base's own.
    assert [entry["rev"] for entry in FIXTURE["handed"]] == [
        "1000000000000000000000-x", "1" + "0" * 400 + "-x", "9007199254740992-x", "9007199254740994-x"]
    assert [entry["idb"]["status"] for entry in FIXTURE["handed"]] == [400, 400, None, None]
    assert all(entry["idb"] == entry["level"] for entry in FIXTURE["handed"])
    edge = FIXTURE["handed"][2]["idb"]
    assert (edge["written"], edge["generation"], edge["ancestors"], edge["after"], edge["replayed"]) == (
        9007199254740992, 9007199254740991, ["x"], {"error": "missing"},
        [{"conflicts": [], "after": {"id": "n.md", "deleted": False}, "serves": "written"}])
    # From 2^53 on a double rounds the next generation: its own at 2^53 and at 2^53 + 1, 2^53 + 4
    # at 2^53 + 2.
    assert (FIXTURE["handed"][3]["idb"]["written"], FIXTURE["handed"][3]["idb"]["generation"]) == (
        9007199254740996, 9007199254740996)
    # Attachment mappings accumulate on a slot, so a stub is still admitted after a merge
    # stemmed the slot that first mapped its digest; the level adapter drops the attachment.
    # Two digests of one body part ways: the second stub is refused by both adapters. A merge's
    # compaction and another document's attachments in one batch leave both attachments held:
    # each request's event is dispatched before the next request is served.
    assert [f["outcome"] for c in FIXTURE["cases"] if c["name"] == "attachment-compaction-order"
            for f in c["files"]] == [None, None, None, "metadata-write"]
    # A local document is a member of the metadata batch: core's checks of the batch reach
    # its attachments before anything is written, so the note of the file is not committed
    # either; with a sound attachment only the local document is refused, after the batch.
    local = {c["name"]: [v["id"] for v in c["views"][-1] if v.get("tree", "present") is not None and v.get("winner")]
             for c in FIXTURE["cases"] if c["name"].startswith("local-attachment-")}
    assert local == {"local-attachment-name": [], "local-attachment-null": [],
                     "local-attachment-number": [], "local-attachment-valid": ["n"],
                     "local-attachment-name-first": []}
    # The generator checks the receive source against the pin before it imports it.
    generator = (Path(__file__).parent.parent / "scripts/extract_winner_vectors.mjs").read_text()
    assert "git('show', `${pin}:src/replication/journal/journalReceive.ts`)" in generator
    # A failure of the generator ends the run instead of becoming a record: the bound on the
    # draws for the lowest order throws the generator's own error, and the wrapper that records
    # what an attempt came to rethrows it. (The suite runs without Node; the run itself is the
    # reviewers' probe: a certain exhaustion exits 1 and writes no fixture.)
    for fragment in ("class GeneratorError extends Error {}",
                     "throw new GeneratorError(`The revision written ranked above",
                     "throw new GeneratorError(`a seed file was refused (",
                     "if (error instanceof GeneratorError) {",
                     # A deadline without an exception of the published database is one too, and one
                     # that arrives after it still ends the run.
                     "if (settled.unsettled && !thrown.length) {",
                     "pending.catch(error => {"):
        assert fragment in generator
    # From the preparation of a starting state to the last probe, no plain error is thrown: the
    # wrapper would record it as an outcome.
    operation = generator[generator.index("  async function openedOver"):generator.index("  const doc = (rev, ids, flags = {}")]
    assert "throw Error(" not in operation and "throw new Error(" not in operation
    # The documents of the writes are the plugin's own: its writer and its deleter, spans of
    # the pinned module checked against the pin as its path read is, run over the published
    # database, and what each hands the put is what the fixture records. No document of a
    # write is written out here: a mirror of the writer once said the device answers a save
    # that names no revision with a conflict where its writer writes over the object a raw
    # get supplies.
    for fragment in ("const entries = pinned('managers/EntryManager/EntryManagerImpls.ts');",
                     r"'export async function putDBEntry(', '\nexport function isTargetFile(',",
                     r"'export async function deleteDBEntryByPath(', '\nexport async function storeDeletionByPathAtRevision('",
                     "vm.runInContext(stripTypeScriptTypes(source.replace(/^export /gm, '')), writerContext);",
                     "await writerContext.deleteDBEntryByPath(readerHost, managers, 'n.md', undefined);",
                     "await writerContext.putDBEntry(readerHost, managers, SAVING_ENTRY(), undefined,",
                     "db.put = async (document, options) => {",
                     "capture = {document: JSON.parse(JSON.stringify(document)), options: {...options}};",
                     "document = JSON.parse(canonical(handed.document));",
                     "result.document = document;"):
        assert fragment in generator, fragment
    assert "pluginDoc" not in generator
    # The writing device's own tree and a receiver's differ where the local merge attaches
    # the new revision under two roots and the published chain names one, and where a double
    # rounds the tree's rooting (pouchdb-merge rootToLeaf and stem): the writer's winner then
    # has no slot, while the record it publishes is rooted one lower and is read. The peer
    # publishes what the device publishes and holds what a receiver holds.
    assert [(entry["name"], op) for entry in FIXTURE["writes"] for op in ("save", "delete")
            if (value := entry["idb"][op].get("value")) and value["ok"]
            and isinstance(value["replayed"][0]["conflicts"], list)
            and value["replayed"][0]["conflicts"] != value["conflicts"]] == [
        ("branch-shared-base-two-roots", "save"), ("branch-shared-base-two-roots", "delete"),
        ("double-edge", "save"), ("double-edge", "delete"),
        ("double-edge-chain", "save"), ("double-edge-chain", "delete"),
        ("tie-inside-the-uuids", "save"), ("tie-at-the-greatest-uuid", "save")]
    assert [(entry["name"], op) for entry in FIXTURE["writes"] for op in ("save", "delete")
            if (value := entry["idb"][op].get("value")) and value["ok"]
            and value["replayed"][0]["after"] != value["after"]] == [
        ("double-limit-tombstone", "save"), ("double-edge", "save"), ("double-edge", "delete"),
        ("double-edge-chain", "save"), ("double-edge-chain", "delete"), ("double-edge-tombstone", "save"),
        ("tie-inside-the-uuids", "save"), ("tie-at-the-greatest-uuid", "save")]
    # The revision named is the base's generation plus one as a double adds it; the chain the
    # plugin reads back is rooted where pouchdb-merge rooted the tree.
    assert [(entry["name"], op) for entry in FIXTURE["writes"] for op in ("save", "delete")
            if (value := entry["idb"][op].get("value")) and value["ok"]
            and value["written"] != value["generation"]] == [
        ("double-limit-tombstone", "save"), ("double-edge", "save"), ("double-edge", "delete"),
        ("double-edge-chain", "save"), ("double-edge-chain", "delete"), ("double-edge-tombstone", "save")]
    assert all(entry["idb"][op]["value"]["written"] == entry["idb"][op]["value"]["generation"]
               for entry in FIXTURE["writes"] for op in ("save", "delete")
               if entry["idb"][op].get("value") and entry["idb"][op]["value"]["ok"]
               and "double-" not in entry["name"])
    assert [case["files"][-1]["outcome"] for case in FIXTURE["cases"]
            if case["name"] == "attachment-two-digests"] == ["metadata-write"]
    assert [case["files"][-1]["outcome"] for case in FIXTURE["cases"]
            if case["name"] in ("attachment-stemmed", "attachment-stem-kept")] == ["metadata-write", None]


# -- What the rule means for a note ---------------------------------------------


def child(rev, ids, base, **changes):
    """A journal record for ``rev`` whose chain is ``ids``, over the base's body."""
    record = {key: value for key, value in base.items()
              if key not in ("_rev", "_deleted", "deleted", "mtime")}
    record.update(changes, _rev=rev)
    record["_revisions"] = {"start": int(rev.split("-", 1)[0]), "ids": ids}
    return record


async def conflict(tmp_path):
    """A note deleted on one device and edited on another, both offline."""
    backend, storage = await write_backend(tmp_path)
    await backend.write_note("n.md", "original\n", create=True)
    base = backend._store.winner("n.md")
    root = base["_rev"].split("-", 1)[1]
    deletion = child("2-" + "d" * 32, ["d" * 32, root], base, deleted=True)
    edit = child("2-" + "e" * 32, ["e" * 32, root], base, children=["h:edit"], mtime=2)
    storage._objects[file_name(0)] = deflate_journal(serialize_journal({}, [deletion]))
    storage._objects[file_name(1)] = deflate_journal(serialize_journal([("h:edit", "edited\n")], [edit]))
    await backend.refresh(force=True)
    return backend, root, deletion, edit


async def arrive(backend, name, record):
    backend._object_storage._objects[name] = deflate_journal(serialize_journal({}, [record]))
    await backend.refresh(force=True)


async def test_note_survives_when_the_device_keeps_the_edit(tmp_path):
    # "Use Conflicted": the losing deletion receives a deleted child.
    backend, root, deletion, _ = await conflict(tmp_path)
    try:
        await arrive(backend, file_name(2), child(
            "3-" + "f" * 32, ["f" * 32, "d" * 32, root], deletion, _deleted=True))
        note = await backend.read_note("n.md")
        assert (note["rev"], note["text"]) == ("2-" + "e" * 32, "edited\n")
        assert await backend.get_meta("n.md") == note["meta"]
        assert [meta["path"] for meta in await backend.list_notes()] == ["n.md"]
    finally:
        await backend.close()


async def test_discarded_edit_is_not_shown_as_live(tmp_path):
    # "Use Base": the losing edit receives a deleted child; the deletion remains.
    backend, root, _, edit = await conflict(tmp_path)
    try:
        await arrive(backend, file_name(2), child(
            "3-" + "f" * 32, ["f" * 32, "e" * 32, root], edit, _deleted=True))
        assert await backend.read_note("n.md") is None
        with pytest.raises(NoteNotFound):
            await backend.get_meta("n.md")
        assert await backend.list_notes() == []
        # The discarded text is still in the store, as history.
        doc_id = path2id("n.md", nfc=True)
        assert [leaf["_rev"][:2] for leaf in backend._store.leaves(doc_id)] == ["3-", "2-"]
        assert [leaf["_rev"][:2] for leaf in backend._store.revisions(doc_id)] == ["1-", "2-", "2-", "3-"]
    finally:
        await backend.close()


# -- A revision tombstone is an absent note for every writer ---------------------


async def tombstoned(tmp_path):
    """A note whose winning revision is a tombstone without ``deleted``."""
    backend, storage = await write_backend(tmp_path)
    await backend.write_note("n.md", "old", create=True)
    old = backend._store.winner("n.md")
    backend._store.apply_journal("tomb", {}, [child(
        "2-t", ["t", old["_rev"].split("-", 1)[1]], old, _deleted=True)])
    storage.put_calls.clear()
    return backend, storage, old


# Starting states the plugin's writer and deleter read the same base over (fixture: writes).
STATES = [entry["name"] for entry in FIXTURE["writes"]]
# PouchDB answers a put over these with an error and writes nothing: a revision core
# refuses, and a winner the tree names by a number no slot was stored under. A save that
# names no revision of its own is no refusal: the plugin's writer writes with the one a raw
# get supplies, as a legacy store does — over a leaf or a type the plugin does not know, or
# a deleted entry whose content does not read, the winner's own revision — and without one
# only where that get reports the document missing.
UNWRITABLE = {"colon-revision": DiagnosticCode.EXISTING_NOTE_HAS_AN_INVALID_REVISION,
              "colon-revision-unknown-type": DiagnosticCode.EXISTING_NOTE_HAS_AN_INVALID_REVISION,
              "missing-body": DiagnosticCode.IS_CORRUPT_THE_WINNING_REVISION_HAS_NO_STORED_BODY,
              "padded-tombstone": DiagnosticCode.IS_CORRUPT_REVISION_NOT_NAMED_BY_THE_TREE,
              "double-limit": DiagnosticCode.IS_CORRUPT_THE_WINNING_REVISION_HAS_NO_STORED_BODY,
              "double-limit-chain": DiagnosticCode.IS_CORRUPT_THE_WINNING_REVISION_HAS_NO_STORED_BODY,
              "exponent-generation": DiagnosticCode.IS_CORRUPT_THE_WINNING_REVISION_HAS_NO_STORED_BODY,
              "nonfinite-hash-supplied": DiagnosticCode.IS_CORRUPT_REVISION_NOT_NAMED_BY_THE_TREE}
# The plugin's path read compares the type before anything else, and over an object used as
# a primitive with a member named toString the engine throws: the read fails, and the save
# and the deletion with it. Nothing is written over such a document.
UNREADABLE = dict.fromkeys(("unreadable-type", "unreadable-type-deleted", "unreadable-type-tombstone"),
                           DiagnosticCode.IS_CORRUPT_ENTRY_TYPE_IS_NOT_A_VALUE_A_DEVICE_CAN_COMPARE)
UNWRITABLE.update(UNREADABLE)
# Over these a device's published database throws inside the put and nothing is written:
# a revision-deleted winner whose generation prints with an exponent is handed back by
# updateDoc to parseDoc, which answers an error, and the tree is read off it
# (pouchdb-adapter-utils lib/index.js:372-377). The peer refuses and publishes nothing.
BROKEN_DEVICE = {"exponent-tombstone", "exponent-tombstone-chain"}
# A device marks an object that is not a live note too, another document's tombstone
# in a shared slot included; the peer deletes live notes only (docs/peer-limitations.md,
# deletion policy).
NOT_LIVE = {"untyped", "logical-deletion", "slot-collision-tombstone", "legacy-deleted-without-data",
            "logical-deletion-eden-null", "logical-deletion-eden-astral",
            "logical-deletion-proto-eden-array", "logical-deletion-proto-eden-null",
            "logical-deletion-proto-eden-null-legacy",
            "logical-deletion-proto-eden-null-untyped", "logical-deletion-proto-eden-null-beside-x",
            "logical-deletion-proto-eden-object", "logical-deletion-proto-attachments",
            "notes-array-type-deleted"}
# A deletion over a body that carries another path than its own document's: the plugin puts
# that object as it is, a record its own rebuild check rejects; the peer refuses it.
FOREIGN_DELETION = {"slot-collision-named-tombstone", "tie-below-every-uuid", "tie-inside-the-uuids",
                    "tie-at-the-greatest-uuid"}


async def seeded(entry, tmp_path):
    backend, storage = await write_backend(tmp_path)
    for index, records in enumerate(entry["files"]):
        replay(backend._store, index, records)
    return backend, storage


def conflicts_of(backend, path="n.md"):
    return collect_conflicts(backend._store._tree(path))


WRITTEN = "<the revision written>"


def read_after(backend, after, doc_id="n.md"):
    """What a raw get of ``doc_id`` returns after an operation is what the device's returned."""
    raw = backend._store.raw_get(doc_id)
    if "error" in after:
        return raw is None
    return raw is not None and (raw["_id"], raw.get("_deleted") is True) == (after["id"], after["deleted"])


def written_hash(rev):
    return rev.split("-", 1)[1]


def named_as_a_uuid(rev):
    """A revision id as pouchdb-utils ``rev`` names one without an argument: a uuid with its
    dashes removed, the version at the twelfth character and the variant at the sixteenth."""
    return re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", written_hash(rev)) is not None


def held_as_receiver(backend, doc_id, written, replayed):
    """The outcome, of those the oracle records for a device that receives ``written``,
    that the peer holds, or ``None``.

    The peer applies its own publication as a device receives it. Where the
    revision written ranks with another leaf the outcome depends on its random
    id, and the oracle records each order.
    """
    mine = [WRITTEN if written_hash(rev) == written_hash(written) else rev
            for rev in conflicts_of(backend, doc_id)]
    for held in replayed:
        if held["conflicts"] == {"error": "deleted"}:
            # A read with the chain fails on the device over a winner the tree marks
            # revision-deleted. Here the winner is one too: a raw get answers missing.
            if backend._store.raw_get(doc_id) is None and read_after(backend, held["after"], doc_id):
                return held
            continue
        if mine == held["conflicts"] and read_after(backend, held["after"], doc_id):
            return held
    return None


@pytest.mark.parametrize("name", STATES)
async def test_a_file_is_put_over_the_base_a_device_reads(tmp_path, name):
    # A file saved on a device names the revision the plugin's path read gives
    # and its put with force names that revision's hash as the new revision's
    # only ancestor: where the tree does not name it the new revision is a root
    # and the leaves there stay as conflicts. Where the save names none, PouchDB
    # attaches the put below a winner the adapter kept deleted, or answers a
    # conflict (fixture: writes, the save over each starting state).
    entry = next(entry for entry in FIXTURE["writes"] if entry["name"] == name)
    backend, storage = await seeded(entry, tmp_path)
    try:
        device = entry["idb"]["save"]
        try:
            base, revisionless = backend._store.put_base("n.md", "n.md")
        except ValueError:
            base, revisionless = REFUSED, None
        if device["base"] is None:
            # The plugin's save names no revision of its own: its writer writes with the one
            # a raw get supplies, as a legacy store does, or without one where that get
            # reports the document missing — no document, one the put is refused over, one
            # whose winner the adapter kept deleted. The base is that object.
            named = ((device.get("value") or {}).get("document") or {}).get("_rev")
            if base is None or base is REFUSED or base.get("_deleted") is True:
                assert named is None, (name, named)
            else:
                assert base["_rev"] == named, (name, base["_rev"], named)
        else:
            assert base is not None and base is not REFUSED
            assert (base["_id"], base["_rev"]) == (device["base"]["id"], device["base"]["rev"])
        # The put is of the device's kind: without a revision, where PouchDB hashes the
        # document, or carrying one, where it names the new revision by a uuid. Over a
        # revision tombstone of a type the path read does not admit the type alone keeps the
        # tombstone from being the base, and the put goes without a revision.
        if base is not REFUSED and (device.get("value") or {}).get("ids"):
            assert revisionless is device["value"]["ids"]["hashed"], (name, revisionless, device["value"]["ids"])
        if name in UNWRITABLE:
            if name in UNREADABLE:
                # The path read failed before the writer was called: no base, no put.
                assert device == {"base": None, "rejected": "ContentReadError"}
            else:
                assert device["value"]["ok"] is False
            with pytest.raises(StorageError) as refused:
                await backend.write_note("n.md", "body", create=True, overwrite=True)
            assert refused.value.diagnostic.code is UNWRITABLE[name]
            assert storage.put_calls == []
            return
        if name in BROKEN_DEVICE:
            assert entry["idb"]["save"]["value"]["status"] == 500
            assert entry["level"]["save"]["unsettled"] is True
            with pytest.raises(StorageError) as refused:
                await backend.write_note("n.md", "body", create=True, overwrite=True)
            assert refused.value.diagnostic.code is DiagnosticCode.EXISTING_NOTE_HAS_AN_INVALID_REVISION
            assert storage.put_calls == []
            return
        device = device["value"]
        result = await backend.write_note("n.md", "body", create=True, overwrite=True)
        record = published_records(storage)[0]
        assert device["ok"]
        assert record["_id"] == device["id"] == "n.md"
        # The document the plugin hands the put, member for member: the same members, and the
        # same values wherever the save's own content and clocks do not give them. A device
        # builds it from the file alone; a member of the base that is no file's is not carried.
        # The chunks, the size and the times are the file's, which the oracle's save does not
        # read: their members are compared, their values are the peer's own.
        device_doc = device["document"]
        assert set(record) - {"_rev", "_revisions"} == set(device_doc) - {"_rev"}
        assert {key: record[key] for key in ("_id", "path", "type")} == {
            key: device_doc[key] for key in ("_id", "path", "type")}
        # core names the revision by the base's generation plus one (1 over a first
        # revision at 0, a sibling of the base's from 2^53 on). The chain published is
        # the one the plugin then reads back, which at the limit of a double starts
        # one below the generation the revision was named by.
        assert record["_rev"] == result["rev"]
        assert int(result["rev"].split("-", 1)[0]) == device["written"]
        assert record["_revisions"]["start"] == device["generation"]
        assert record["_revisions"]["ids"][1:] == device["ancestors"]
        # Where the plugin's put carries the base's revision it names the new one by a uuid, so
        # over a leaf whose id lies below every uuid the write always wins. Without a revision
        # PouchDB hashes the device's own document; the peer's document is its own, so it draws
        # the id, which ranks the same way.
        if not device["ids"]["hashed"]:
            assert named_as_a_uuid(result["rev"])
        # The peer applies its own publication as a device receives it, so it holds
        # what a receiver holds, not what the device that wrote holds.
        held = held_as_receiver(backend, "n.md", result["rev"], device["replayed"])
        assert held is not None, (conflicts_of(backend), backend._store.raw_get("n.md"))
        if held["serves"] == "written":
            assert (await backend.read_note("n.md"))["text"] == "body"
            # A receiver names the revision by the published chain
            # (pouchdb-adapter-utils parseDoc), a writer by its put: one apart at the
            # limit of a double, where the chain starts below the generation named.
            assert await backend.get_meta("n.md") == dict(
                result, rev=f'{record["_revisions"]["start"]}-{written_hash(result["rev"])}')
        elif held["serves"] == "other":
            # The write lost to a leaf the plugin still shows: one of the note's own, or
            # the leaf it wrote over, where a double's rounding roots the tree anew.
            note = await backend.read_note("n.md")
            assert note is not None and note["rev"] != result["rev"] and note["text"] != "body"
        else:
            # A deletion, or a body another document's tombstone left in the winner's slot.
            assert await backend.read_note("n.md") is None
        if name in ("slot-collision", "slot-collision-ctime"):
            # A device builds the new document from the file alone: of the entry
            # the path read gave over the shared slot nothing is kept but the revision —
            # nor its creation time, where the body has one: the peer has no file to read
            # one from and takes the save's time, as for a new note.
            assert "mark" not in record and record["ctime"] == result["ctime"]
            assert record["ctime"] == record["mtime"]
    finally:
        await backend.close()


async def test_a_note_two_leaves_name_alike_is_listed_and_read_as_the_plugin_reads_it(tmp_path):
    # The stored tree names the winner deleted, and the adapter kept the other leaf's
    # name with "not deleted". A plain get answers deleted; the plugin's path read then
    # asks the keyed listing for the current revision and reads that one by name, which
    # gives the live body. The peer lists it and reads it the same way; its writer's raw
    # get still finds no base, and a write that names no revision conflicts on a device.
    entry = next(entry for entry in FIXTURE["writes"] if entry["name"] == "nonfinite-hash-and-null-tombstone")
    backend, _ = await seeded(entry, tmp_path)
    try:
        assert [(meta["path"], meta["rev"]) for meta in await backend.list_notes()] == [("n.md", "1-Infinity")]
        note = await backend.read_note("n.md")
        assert (note["rev"], note["text"]) == ("1-Infinity", "")
        assert await backend.get_meta("n.md") == note["meta"]
        assert await backend.read_text_note("n.md") is not None
        # The plugin's writer of a deletion still reads a raw get, which answers deleted.
        assert backend._store.raw_get("n.md") is None
    finally:
        await backend.close()


@pytest.mark.parametrize("name", STATES)
async def test_a_deletion_is_put_over_the_object_a_device_reads(tmp_path, name):
    # deleteDBEntryByPath puts the object the raw get returned, so over a shared
    # slot it is the other document that receives the deletion (fixture: writes).
    entry = next(entry for entry in FIXTURE["writes"] if entry["name"] == name)
    backend, storage = await seeded(entry, tmp_path)
    try:
        device = entry["idb"]["delete"].get("value")
        if "rejected" in entry["idb"]["delete"]:
            # The plugin's deleter compares the type with "leaf" before anything else, and
            # over a type the engine cannot compare it fails before any put.
            assert name in UNREADABLE and backend._store.raw_get("n.md") is not None
            with pytest.raises(StorageError) as refused:
                await backend.delete_note("n.md")
            assert refused.value.diagnostic.code is UNREADABLE[name]
            assert storage.put_calls == []
            return
        if device is not None and device["status"] == 400:
            with pytest.raises(StorageError) as refused:
                await backend.delete_note("n.md")
            assert refused.value.diagnostic.code is DiagnosticCode.IS_CORRUPT_REVISION_NOT_NAMED_BY_THE_TREE
            assert storage.put_calls == []
            return
        before = backend._store._tree("n.md")
        if name in FOREIGN_DELETION:
            with pytest.raises(StorageError) as refused:
                await backend.delete_note("n.md")
            assert refused.value.diagnostic.code is DiagnosticCode.METADATA_PATH_IDENTITY_MISMATCH_OR_COLLISION_REBUILD_FETCH_REQUIRED
            assert storage.put_calls == []
            return
        deleted = await backend.delete_note("n.md")
        if not device["ok"] or name in NOT_LIVE:
            assert deleted is False and storage.put_calls == []
            return
        assert deleted is True
        record = published_records(storage)[0]
        assert record["_id"] == device["id"]
        assert not device["ids"]["hashed"] and named_as_a_uuid(record["_rev"])
        assert int(record["_rev"].split("-", 1)[0]) == device["written"]
        assert record["_revisions"]["start"] == device["generation"]
        assert record["_revisions"]["ids"][1:] == device["ancestors"]
        # The marks as the plugin's deleter leaves them: `deleted` with the time on a plain
        # or newnote entry, `_deleted` on a legacy note, its body as stored.
        assert record.get("_deleted") is device["document"].get("_deleted")
        assert record.get("deleted") is device["document"].get("deleted")
        # The object the raw get returned, marked: the members the device puts, no more.
        assert set(record) - {"_rev", "_revisions"} == set(device["document"]) - {"_rev"}
        held = held_as_receiver(backend, device["id"], record["_rev"], device["replayed"])
        assert held is not None, (conflicts_of(backend, device["id"]), backend._store.raw_get(device["id"]))
        if device["id"] != "n.md":
            # The document asked for is untouched, and stays one no reader
            # serves; the deletion sits in the document whose body its
            # winner's slot holds.
            assert backend._store._tree("n.md") == before
        elif held["serves"] == "other":
            # At the limit of a double the record a receiver builds is rooted beside
            # the leaf written over, which still wins on id: the note reads as it did.
            note = await backend.read_note("n.md")
            assert note is not None and note["rev"] != record["_rev"]
        else:
            assert await backend.read_note("n.md") is None
    finally:
        await backend.close()


@pytest.mark.parametrize("name, kind, text", [
    ("legacy-live", "notes", "legacy"), ("notes-array-type", "notes", "legacy"),
    ("plain-array-type", "plain", ""), ("plain-nested-array-type", "plain", "")])
async def test_a_type_that_compares_equal_to_a_string_is_that_type(tmp_path, name, kind, text):
    # The plugin compares a document's type with `==`, and an array is joined for it: a
    # body typed ["plain"] is a plain entry and one typed ["notes"] a legacy note. The peer
    # reads and lists such a note as that type, and spells the type as a device spells it
    # where it uses it as a string.
    entry = next(entry for entry in FIXTURE["writes"] if entry["name"] == name)
    backend, _ = await seeded(entry, tmp_path)
    try:
        note = await backend.read_note("n.md")
        assert (note["text"], note["is_text"], note["meta"]["type"]) == (text, True, kind)
        assert await backend.get_meta("n.md") == note["meta"]
        assert [(meta["path"], meta["type"]) for meta in await backend.list_notes()] == [("n.md", kind)]
    finally:
        await backend.close()


@pytest.mark.parametrize("name", ["object-type", "object-type-tombstone"])
async def test_an_object_is_no_type_the_plugin_knows(tmp_path, name):
    # An object compared with a string is "[object Object]": no type the plugin's path read
    # answers for, so the note is not read, listed or described, as for a type it does not know.
    entry = next(entry for entry in FIXTURE["writes"] if entry["name"] == name)
    backend, _ = await seeded(entry, tmp_path)
    try:
        assert await backend.read_note("n.md") is None
        assert await backend.read_text_note("n.md") is None
        assert await backend.list_notes() == []
    finally:
        await backend.close()


@pytest.mark.parametrize("name", ["unreadable-type", "unreadable-type-deleted", "unreadable-type-tombstone"])
async def test_a_type_the_engine_cannot_compare_fails_the_read(tmp_path, name):
    # The path read compares the type before anything else; an object used as a primitive
    # with a member named toString is a TypeError there, and the plugin's read of the entry
    # fails. Nothing is read over such a document on a device, and nothing saved or deleted
    # over it. The peer answers the typed error for a read, and its listing leaves the
    # document out, where a device's own listing fails on it.
    entry = next(entry for entry in FIXTURE["writes"] if entry["name"] == name)
    backend, storage = await seeded(entry, tmp_path)
    try:
        code = DiagnosticCode.IS_CORRUPT_ENTRY_TYPE_IS_NOT_A_VALUE_A_DEVICE_CAN_COMPARE
        for read in (backend.read_note("n.md"), backend.read_text_note("n.md"), backend.get_meta("n.md")):
            with pytest.raises(StorageError) as refused:
                await read
            assert refused.value.diagnostic.code is code
        with pytest.raises(StorageError) as refused:
            await backend.write_note("n.md", "body", create=True, overwrite=True)
        assert refused.value.diagnostic.code is code and storage.put_calls == []
        if name != "unreadable-type-tombstone":
            # Over a revision tombstone a raw get reports the document missing: the deleter
            # writes nothing and answers false.
            with pytest.raises(StorageError) as refused:
                await backend.delete_note("n.md")
            assert refused.value.diagnostic.code is code
        else:
            assert await backend.delete_note("n.md") is False
        assert storage.put_calls == [] and await backend.list_notes() == []
    finally:
        await backend.close()


async def test_a_type_is_compared_only_where_the_read_reaches_it(tmp_path, monkeypatch):
    # Over a revision tombstone whose revision holds a colon the IndexedDB adapter reads
    # the revision back cut at the colon; the revision the listing named is not confirmed
    # by the one the body spells, and the path read answers absent before it compares the
    # type. Nothing is read; a save names no base of its own, a raw get reports the
    # document missing, and the put goes without a revision. The level core reads the
    # revision whole and fails on the type (fixture: the save, rejected there).
    entry = next(entry for entry in FIXTURE["writes"] if entry["name"] == "unreadable-colon-tombstone")
    backend, storage = await seeded(entry, tmp_path)
    try:
        assert entry["level"]["save"] == {"base": None, "rejected": "ContentReadError"}
        assert await backend.read_note("n.md") is None and await backend.read_text_note("n.md") is None
        with pytest.raises(NoteNotFound):
            await backend.get_meta("n.md")
        assert await backend.list_notes() == [] and await backend.delete_note("n.md") is False
        assert storage.put_calls == []
        # The put went without a revision, so the peer draws the id uniformly, not by uuid4.
        # A uniform draw happens to be shaped as a uuid one time in thirty-two: the draw is
        # told apart by what it returns, not by the id's shape.
        monkeypatch.setattr(storage_journal.uuid, "uuid4", lambda: types.SimpleNamespace(hex="b" * 32))
        await backend.write_note("n.md", "body", create=True, overwrite=True)
        record = published_records(storage)[0]
        device = entry["idb"]["save"]["value"]
        assert (device["ids"]["hashed"], int(record["_rev"].split("-", 1)[0]), record["_revisions"]["ids"][1:]) == (
            True, 3, ["b:c", "a"])
        assert record["_rev"] != "3-" + "b" * 32 and (await backend.read_note("n.md"))["text"] == "body"
    finally:
        await backend.close()


@pytest.mark.parametrize("index", [0, 1, 2, 3])
async def test_a_base_no_raw_get_hands_is_taken_as_the_device_takes_it(tmp_path, index):
    # No raw get hands such a revision: a tree names the winner by the print of its
    # position, and no slot is stored under it. Handed one all the same, core names the
    # next revision by the base's generation plus one, as a double adds it, and bulkDocs
    # refuses a name that prints with an exponent (pouchdb-core lib/index.js:419-432,
    # :963). The oracle gives the put the base directly.
    entry = FIXTURE["handed"][index]
    device = entry["idb"]
    backend, _ = await write_backend(tmp_path)
    try:
        body = {"_id": "n.md", "path": "n.md", "type": "plain", "children": []}
        base = {"_id": "n.md", "_rev": entry["rev"]}
        if not device["ok"]:
            with pytest.raises(StorageError, match="invalid revision"):
                backend._next_revision(body, base)
            return
        result = backend._next_revision(body, base)
        assert int(result["_rev"].split("-", 1)[0]) == device["written"]
        assert result["_revisions"]["start"] == device["generation"]
        assert result["_revisions"]["ids"][1:] == device["ancestors"]
    finally:
        await backend.close()


async def test_tombstone_is_absent_for_every_reader(tmp_path):
    backend, _, _ = await tombstoned(tmp_path)
    try:
        assert await backend.read_note("n.md") is None
        with pytest.raises(NoteNotFound):
            await backend.get_meta("n.md")
        assert await backend.list_notes() == []
    finally:
        await backend.close()


@pytest.mark.parametrize("create, overwrite", [(True, False), (True, True)])
async def test_create_over_a_tombstone_descends_from_it(tmp_path, create, overwrite):
    # PouchDB's updateDoc attaches a first write over a revision-deleted
    # winner below that winner; the note lives again as its child.
    backend, storage, old = await tombstoned(tmp_path)
    try:
        result = await backend.write_note("n.md", "new", create=create, overwrite=overwrite)
        record = published_records(storage)[0]
        assert record["_revisions"] == {
            "start": 3, "ids": [record["_rev"].split("-", 1)[1], "t", old["_rev"].split("-", 1)[1]]}
        assert record["_rev"] == result["rev"]
        assert (await backend.read_note("n.md"))["text"] == "new"
        assert await backend.get_meta("n.md") == result
        assert "_deleted" not in backend._store.winner("n.md")
        # The tombstone is no longer a leaf: the new revision hangs below it.
        assert [(leaf["_rev"][:2], leaf.get("_deleted")) for leaf in backend._store.leaves(path2id("n.md", nfc=True))] == [
            ("3-", None)]
    finally:
        await backend.close()


async def test_update_of_a_tombstone_is_not_found_and_publishes_nothing(tmp_path):
    backend, storage, old = await tombstoned(tmp_path)
    try:
        for overwrite in (False, True):
            with pytest.raises(NoteNotFound):
                await backend.write_note("n.md", "new", overwrite=overwrite)
        assert storage.put_calls == []
        assert await backend.read_note("n.md") is None
    finally:
        await backend.close()


async def test_delete_of_a_tombstone_changes_nothing(tmp_path):
    backend, storage, _ = await tombstoned(tmp_path)
    try:
        assert not await backend.delete_note("n.md")
        assert storage.put_calls == []
    finally:
        await backend.close()


@pytest.mark.parametrize("operation", ["copy_note", "rename_note"])
async def test_copy_onto_a_tombstone_descends_from_it(tmp_path, operation):
    backend, storage, old = await tombstoned(tmp_path)
    try:
        await backend.write_note("source.md", "source", create=True)
        storage.put_calls.clear()
        result = await getattr(backend, operation)("source.md", "n.md")
        record = published_records(storage)[0]
        assert record["_rev"] == result["rev"]
        assert record["_revisions"] == {
            "start": 3, "ids": [record["_rev"].split("-", 1)[1], "t", old["_rev"].split("-", 1)[1]]}
        assert (await backend.read_note("n.md"))["text"] == "source"
    finally:
        await backend.close()


async def test_create_over_a_document_that_is_not_a_note_descends_from_it(tmp_path):
    backend, storage = await write_backend(tmp_path)
    try:
        # A record without a note type at the note's path: a device's raw get
        # still returns it and the plugin writes below its revision.
        backend._store.apply_journal("seed", {}, [
            {"_id": "n.md", "_rev": "2-e", "path": "n.md", "_revisions": {"start": 2, "ids": ["e", "a"]}}])
        assert await backend.read_note("n.md") is None
        result = await backend.write_note("n.md", "body", create=True)
        record = published_records(storage)[0]
        assert record["_revisions"]["start"] == 3 and record["_revisions"]["ids"][1:] == ["e", "a"]
        assert result["rev"] == record["_rev"]
        assert (await backend.read_note("n.md"))["text"] == "body"
    finally:
        await backend.close()


def published_records(storage):
    """The metadata records of the one journal the backend published."""
    assert len(storage.put_calls) == 1
    return parse_journal(inflate_journal(storage.put_calls[0][1])).docs


async def test_new_revision_keeps_the_device_chain_limit(tmp_path):
    # A device reports the stemmed path of the base, at most 100 revisions, and
    # publishes the new revision with itself in front of it.
    backend, storage = await write_backend(tmp_path)
    try:
        chain = [f"h{index}" for index in range(99, -1, -1)]
        backend._store.apply_journal("seed", {}, [
            {"_id": "a.md", "_rev": "100-h99", "type": "plain", "path": "a.md", "children": [],
             "_revisions": {"start": 100, "ids": chain}}])
        await backend.write_note("a.md", "body")
        record = published_records(storage)[0]
        assert record["_revisions"] == {"start": 101, "ids": [record["_rev"].split("-", 1)[1], *chain[:99]]}
    finally:
        await backend.close()


async def test_a_winner_the_tree_does_not_name_is_read_as_the_plugin_reads_it_and_written_over_as_a_device_does(
        tmp_path):
    # The revision "2-7" does not name the numeric hash 7, so a device's get with
    # revs finds no path for it. The plugin's path read asks for no chain: it gives
    # the body by the kept name, and so do the peer's readers, its listing and its
    # scans. A file saved over it takes the revision the path read gives, and the put
    # makes the new revision a root above "7", the old winner staying beside it as a
    # conflict.
    backend, storage = await write_backend(tmp_path)
    try:
        await backend.write_note("keep.md", "body", create=True)
        storage.put_calls.clear()
        backend._store.apply_journal("seed", {}, [
            {"_id": "m.md", "_rev": "2-7", "type": "notes", "path": "m.md", "data": "text",
             "_revisions": {"start": 2, "ids": [7, "a"]}}])
        note = await backend.read_note("m.md")
        assert (note["rev"], note["text"]) == ("2-7", "text")
        assert (await backend.read_text_note("m.md"))["text"] == "text"
        assert await backend.get_meta("m.md") == note["meta"]
        assert [meta["path"] for meta in await backend.list_notes()] == ["keep.md", "m.md"]
        scanned = [item async for item in backend.iterate_texts()]
        assert [(meta["path"], text) for meta, text in scanned] == [("keep.md", "body"), ("m.md", "text")]
        result = await backend.write_note("m.md", "new", create=True, overwrite=True)
        record = published_records(storage)[0]
        assert record["_revisions"]["ids"][1:] == ["7"] and record["_revisions"]["start"] == 3
        assert conflicts_of(backend, "m.md") == ["2-7"]
        assert (await backend.read_note("m.md"))["text"] == "new"
        assert await backend.get_meta("m.md") == result
        assert [meta["path"] for meta in await backend.list_notes()] == ["keep.md", "m.md"]
    finally:
        await backend.close()


@pytest.mark.parametrize("leaf", [7, "x"], ids=["number", "string"])
async def test_a_winner_the_tree_does_not_name_is_copied_and_moved_as_any_note_is(tmp_path, leaf):
    # Copying and moving read the note first: by the plugin's path read, which asks
    # for no chain, the revision "2-7" is served like any other. The rename retires its
    # source as a file gone is deleted: a legacy note by a revision tombstone, a child of
    # the revision the tree names. Where the tree names it by a number, the tombstone is
    # a root beside the live leaf, which stays the winner on a device as here (fixture:
    # the deletion over `numeric-hash`): the source remains.
    backend, _ = await write_backend(tmp_path)
    try:
        backend._store.apply_journal("seed", {}, [
            {"_id": "m.md", "_rev": f"2-{leaf}", "type": "notes", "path": "m.md", "data": "text",
             "_revisions": {"start": 2, "ids": [leaf, "a"]}}])
        await backend.copy_note("m.md", "copy.md")
        assert (await backend.read_note("copy.md"))["text"] == "text"
        await backend.rename_note("m.md", "moved.md")
        assert (await backend.read_note("moved.md"))["text"] == "text"
        source = await backend.read_note("m.md")
        if isinstance(leaf, str):
            assert source is None
        else:
            assert source["text"] == "text" and source["rev"] == "2-7"
    finally:
        await backend.close()


@pytest.mark.parametrize("state", ["mixed", "tombstone-without-children", "eden-null", "legacy-eden-null",
                                    "unknown-type"])
async def test_a_copy_and_a_rename_name_their_destination_as_a_save_does(tmp_path, monkeypatch, state):
    # The destination of a copy or a rename is a file saved over whatever the destination
    # path holds: the same base a save names there, whatever the source is, and the same
    # draw naming its revision. (A uniform draw happens to be shaped as a uuid one time in
    # thirty-two, so the draw is told apart by what it returns, not by the id's shape.)
    monkeypatch.setattr(storage_journal.uuid, "uuid4", lambda: types.SimpleNamespace(hex="b" * 32))
    seeds = {
        "mixed": [{'_id': 'n', '_rev': '1-x', 'type': 'plain', 'path': 'n.md', 'children': [],
                   '_revisions': {'start': 1, 'ids': [float('inf')]}},
                  {'_id': 'n.md', '_rev': '1-null', 'type': 'plain', 'path': 'n.md', 'children': [],
                   '_deleted': True, '_revisions': {'start': 1, 'ids': ['null']}}],
        "tombstone-without-children": [{'_id': 'n.md', '_rev': '2-b', 'type': 'plain', 'path': 'n.md',
                                        '_deleted': True, '_revisions': {'start': 2, 'ids': ['b', 'a']}}],
        "eden-null": [{'_id': 'n.md', '_rev': '2-b', 'type': 'plain', 'path': 'n.md', 'children': [],
                       'eden': {'unused': None}, '_deleted': True, '_revisions': {'start': 2, 'ids': ['b', 'a']}}],
        "legacy-eden-null": [{'_id': 'n.md', '_rev': '2-b', 'type': 'notes', 'path': 'n.md', 'eden': {'unused': None},
                              'deleted': True, '_revisions': {'start': 2, 'ids': ['b', 'a']}}],
        "unknown-type": [{'_id': 'n.md', '_rev': '2-b', 'type': 'weird', 'path': 'n.md',
                          '_revisions': {'start': 2, 'ids': ['b', 'a']}}],
    }[state]
    for operation in ("copy", "rename"):
        backend, storage = await write_backend(tmp_path / operation)
        try:
            await backend.write_note("keep.md", "text", create=True)
            backend._store.apply_journal("seed", {}, seeds)
            base, revisionless = backend._store.put_base("n.md", "n.md")
            storage.put_calls.clear()
            await getattr(backend, f"{operation}_note")("keep.md", "n.md", overwrite=True)
            record = next(record for record in parse_journal(inflate_journal(storage.put_calls[0][1])).docs
                          if record["_id"] == "n.md")
            # A copy publishes one record; a rename also retires its source, over the object a
            # raw get returns.
            assert len(parse_journal(inflate_journal(storage.put_calls[0][1])).docs) == (1 if operation == "copy" else 2)
            assert record["_rev"].split("-", 1)[1] != base["_rev"].split("-", 1)[1]
            assert (record["_rev"].split("-", 1)[1] == "b" * 32) is (not revisionless)
        finally:
            await backend.close()


async def test_a_renamed_source_is_retired_over_the_object_a_raw_get_returns(tmp_path):
    # A device renames by saving the destination and then deleting the source as any file
    # that is gone is deleted: over the object a raw get returns. Where that get finds no
    # live note the deletion publishes nothing and the source stays, as it stays on a device.
    backend, storage = await write_backend(tmp_path)
    try:
        await backend.write_note("keep.md", "text", create=True)
        backend._store.apply_journal("seed", {}, [
            {'_id': 'n.md', '_rev': '1-x', 'type': 'plain', 'path': 'n.md', 'children': [],
             '_revisions': {'start': 1, 'ids': [float('inf')]}},
            {'_id': 'n.md', '_rev': '1-null', 'type': 'plain', 'path': 'n.md', 'children': [],
             '_deleted': True, '_revisions': {'start': 1, 'ids': ['null']}}])
        storage.put_calls.clear()
        await backend.rename_note("n.md", "moved.md")
        docs = parse_journal(inflate_journal(storage.put_calls[0][1])).docs
        assert [doc["_id"] for doc in docs] == ["moved.md"]
        assert (await backend.read_note("moved.md"))["text"] == ""
        assert (await backend.read_note("n.md"))["rev"] == "1-Infinity"
        # An ordinary source is retired, over the same object the raw get returns.
        await backend.rename_note("keep.md", "kept.md")
        docs = parse_journal(inflate_journal(storage.put_calls[-1][1])).docs
        assert sorted(doc["_id"] for doc in docs) == ["keep.md", "kept.md"]
        assert [doc.get("deleted") for doc in docs if doc["_id"] == "keep.md"] == [True]
    finally:
        await backend.close()


@pytest.mark.parametrize("state, drawn", [("absent", "uniform"), ("live", "uuid"), ("tombstone", "uuid"),
                                          ("unreadable tombstone", "uniform"), ("legacy note with a null eden", "uniform")])
async def test_the_id_of_a_revision_is_drawn_as_the_device_draws_it(tmp_path, monkeypatch, state, drawn):
    # Where a save carries a base, PouchDB names the revision by a uuid; where its put carries
    # none, PouchDB hashes the document, which the peer does not hold: it draws uniformly there.
    # The journal's own name is drawn uniformly in every case, after the revision.
    draws = []
    monkeypatch.setattr(storage_journal.secrets, "token_hex",
                        lambda length: draws.append("uniform") or "a" * 32)
    monkeypatch.setattr(storage_journal.uuid, "uuid4",
                        lambda: draws.append("uuid") or types.SimpleNamespace(hex="b" * 32))
    backend, storage = await write_backend(tmp_path)
    try:
        if state == "live":
            await backend.write_note("n.md", "old", create=True)
            draws.clear()
            storage.put_calls.clear()
        elif state == "tombstone":
            backend._store.apply_journal("seed", {}, [
                {"_id": "n.md", "_rev": "2-b", "type": "plain", "path": "n.md", "children": [],
                 "_deleted": True, "_revisions": {"start": 2, "ids": ["b", "a"]}}])
        elif state == "unreadable tombstone":
            backend._store.apply_journal("seed", {}, [
                {"_id": "n.md", "_rev": "2-b", "type": "plain", "path": "n.md", "children": ["h:missing"],
                 "_deleted": True, "_revisions": {"start": 2, "ids": ["b", "a"]}}])
        elif state == "legacy note with a null eden":
            backend._store.apply_journal("seed", {}, [
                {"_id": "n.md", "_rev": "2-b", "type": "notes", "path": "n.md", "data": "text",
                 "eden": {"unused": None}, "_deleted": True, "_revisions": {"start": 2, "ids": ["b", "a"]}}])
        await backend.write_note("n.md", "new", create=True, overwrite=True)
    finally:
        await backend.close()
    record = published_records(storage)[0]
    assert draws[0] == drawn and draws[1:] == ["uniform"]
    assert record["_rev"].split("-", 1)[1] == ("a" if drawn == "uniform" else "b") * 32


def store_tree(backend, doc_id, tree):
    """Store a changed tree as the store stores one: the winner's name with it,
    as an adapter that wrote such a tree would have kept it."""
    with backend._store._conn:
        backend._store._store_tree(doc_id, tree)


def legacy_chunk_file(backend, chunk_id, data):
    """A chunk file as a release before chunk documents wrote it."""
    chunk_file = backend._store._chunk_path(chunk_id)
    chunk_file.parent.mkdir(parents=True, exist_ok=True)
    chunk_file.write_bytes(data.encode("utf-8"))


async def test_a_note_is_not_published_over_a_chunk_whose_body_is_missing(tmp_path):
    # Copilot's finding on PR #7. A chunk whose tree is there and whose body is
    # not counts as held, so the receive path would never replace it: a note
    # referring to it could be confirmed and not read. The write is refused
    # before anything is published, with the reason the readers give.
    backend, storage = await write_backend(tmp_path)
    try:
        unsound = chunk_id_for("unsound")
        backend._store.apply_journal("seed", {}, [{"_id": unsound, "_rev": "1-u", "type": "leaf", "data": "unsound"}])
        tree = backend._store._tree(unsound)
        tree[0][1][0] = 7
        store_tree(backend, unsound, tree)
        assert backend._store.winner(unsound) is None
        storage.put_calls.clear()
        with pytest.raises(StorageError) as refused:
            await backend.write_note("x.md", "unsound", create=True)
        assert refused.value.diagnostic.code is DiagnosticCode.IS_CORRUPT_A_CONTENT_CHUNK_IS_MISSING
        assert storage.put_calls == []
        assert await backend.read_note("x.md") is None
    finally:
        await backend.close()


async def test_the_chunk_document_decides_over_a_file_of_an_earlier_release(tmp_path):
    # Where a chunk document exists, the note is assembled from it, whatever
    # a file of an earlier release says. A chunk document whose tree names no
    # stored body is missing, as a device's get reports it, and is not read
    # through a file either.
    backend, _ = await write_backend(tmp_path)
    try:
        sound, unsound = chunk_id_for("sound"), chunk_id_for("unsound")
        backend._store.apply_journal("seed", {}, [
            {"_id": sound, "_rev": "1-s", "type": "leaf", "data": "held"},
            {"_id": unsound, "_rev": "1-u", "type": "leaf", "data": "held"},
            {"_id": "sound.md", "_rev": "1-m", "type": "plain", "path": "sound.md", "children": [sound]},
            {"_id": "unsound.md", "_rev": "1-m", "type": "plain", "path": "unsound.md", "children": [unsound]},
        ])
        # State whose tree names the winning revision by number, as a corrupt
        # or hand-written state may; no record can make it, since a chunk's
        # revision is always the hash of its body.
        tree = backend._store._tree(unsound)
        tree[0][1][0] = 7
        store_tree(backend, unsound, tree)
        legacy_chunk_file(backend, sound, "stale file")
        legacy_chunk_file(backend, unsound, "file-hidden")
        assert (await backend.read_note("sound.md"))["text"] == "held"
        with pytest.raises(StorageError) as refused:
            await backend.read_note("unsound.md")
        # The winner "1-7" names no stored body: the chunk is missing.
        assert refused.value.diagnostic.code is DiagnosticCode.IS_CORRUPT_A_CONTENT_CHUNK_IS_MISSING
        assert [meta["path"] for meta in await backend.list_notes()] == ["sound.md", "unsound.md"]
        # A record for a chunk the state holds is skipped, a deleted one too:
        # selectChunksToSave keeps only identifiers the device does not hold.
        backend._store.apply_journal("again", {}, [
            {"_id": sound, "_rev": "2-g", "type": "leaf", "data": "x", "_deleted": True,
             "_revisions": {"start": 2, "ids": ["g", "s"]}}])
        assert (await backend.read_note("sound.md"))["text"] == "held"
        # A chunk received as deleted is missing on every device.
        gone = chunk_id_for("gone")
        backend._store.apply_journal("gone", {}, [
            {"_id": gone, "_rev": "2-g", "type": "leaf", "data": "x", "_deleted": True},
            {"_id": "gone.md", "_rev": "1-m", "type": "plain", "path": "gone.md", "children": [gone]}])
        with pytest.raises(StorageError):
            await backend.read_note("gone.md")
    finally:
        await backend.close()


async def test_a_winner_that_names_no_stored_body_is_missing_as_a_device_reports_it(tmp_path):
    # A padded start is kept in the revision and converted in the tree: the
    # winner's name and the stored body's name differ. A device's get looks
    # the winner up by name and reports it missing before it reads the tree.
    backend, _ = await write_backend(tmp_path)
    try:
        backend._store.apply_journal("seed", {}, [
            {"_id": "p.md", "_rev": "2-a", "type": "plain", "path": "p.md", "children": [],
             "_revisions": {"start": " -1 ", "ids": ["a"]}}])
        assert backend._store.winner("p.md") is None
        assert [leaf["_rev"] for leaf in backend._store.leaves("p.md")] == ["-1-a"]
        assert await backend.read_note("p.md") is None
        assert await backend.list_notes() == []
    finally:
        await backend.close()


async def test_a_file_of_an_earlier_release_is_read_only_for_a_chunk_no_document_names(tmp_path):
    # A release before chunk documents held a compact chunk as a file alone.
    # It is still read from there, and a record for it does not replace it.
    backend, storage = await write_backend(tmp_path)
    try:
        chunk = chunk_id_for("legacy")
        legacy_chunk_file(backend, chunk, "legacy body")
        backend._store.apply_journal("old", {}, [{"_id": "n.md", "_rev": "1-a", "type": "plain", "path": "n.md",
                                                   "children": [chunk]}])
        assert (await backend.read_note("n.md"))["text"] == "legacy body"
        backend._object_storage._objects[file_name(0)] = deflate_journal(
            ("~" + chunk + "\x1freplacement\n" + json.dumps({"_id": "n.md", "_rev": "1-b", "type": "plain",
                                                             "path": "n.md", "children": [chunk]}) + "\n").encode("utf-8"))
        await backend.refresh(force=True)
        assert (await backend.read_note("n.md"))["text"] == "legacy body"
        assert backend._store._chunk_path(chunk).read_bytes() == b"legacy body"
        assert backend._store._tree(chunk) is None
    finally:
        await backend.close()


async def test_a_chunk_record_is_stored_over_a_file_that_does_not_read(tmp_path):
    # A file of an earlier release stands for the chunk document only where it reads as a
    # document's data does: as text. One that does not read stands for nothing — a device
    # skips a chunk record only for a chunk it holds — and the journal's record is stored as
    # a document over it. The file is processed once; without the record the note would read
    # the file for good, unreadable.
    backend, _ = await write_backend(tmp_path)
    try:
        piece = "piece of text"
        chunk = chunk_id_for(piece)
        legacy_chunk_file(backend, chunk, "written first")
        backend._store._chunk_path(chunk).write_bytes(b"\xff\xfe")
        backend._store.apply_journal("j", {}, [
            {"_id": chunk, "_rev": "1-c", "type": "leaf", "data": piece},
            {"_id": "n.md", "_rev": "1-m", "type": "plain", "path": "n.md", "children": [chunk]}])
        assert backend._store.processed("j") and backend._store.winner(chunk)["data"] == piece
        assert (await backend.read_note("n.md"))["text"] == piece
    finally:
        await backend.close()


async def test_an_empty_file_of_an_earlier_release_is_an_empty_chunk(tmp_path):
    # A chunk of empty data is a chunk: a release before chunk documents wrote one as an
    # empty file, and a device holds one as a document. Either skips a later record for the
    # chunk, and a note naming the chunk reads "" — as a device reads it (native PouchDB,
    # both adapters; the parity review of round 41).
    backend, _ = await write_backend(tmp_path)
    try:
        chunk = chunk_id_for("empty")
        legacy_chunk_file(backend, chunk, "written first")
        backend._store._chunk_path(chunk).write_bytes(b"")
        backend._store.apply_journal("j", {}, [
            {"_id": "n.md", "_rev": "1-m", "type": "plain", "path": "n.md", "children": [chunk]}])
        assert (await backend.read_note("n.md"))["text"] == ""
        backend._store.apply_journal("later", {}, [
            {"_id": chunk, "_rev": "1-c", "type": "leaf", "data": "replacement"},
            {"_id": "n.md", "_rev": "2-m", "type": "plain", "path": "n.md", "children": [chunk]}])
        assert backend._store.processed("later") and backend._store._tree(chunk) is None
        assert (await backend.read_note("n.md"))["text"] == ""
    finally:
        await backend.close()


async def test_a_compact_record_is_received_as_a_chunk_document(tmp_path):
    # Through the backend: a held chunk is kept, two records for one chunk in
    # a file fail it after the first is written, and no file is written for
    # a chunk received since: it is held as a document.
    backend, storage = await write_backend(tmp_path)
    chunk = chunk_id_for("piece")
    try:
        def journal(*records):
            return deflate_journal("".join(records).encode("utf-8"))

        note = json.dumps({"_id": "n.md", "_rev": "1-a", "type": "plain", "path": "n.md", "children": [chunk]}) + "\n"
        backend._object_storage._objects[file_name(0)] = journal(
            "~" + chunk + "\x1ffirst\n", "~" + chunk + "\x1fsecond\n", note)
        with pytest.raises(StorageError):
            await backend.refresh(force=True)
        assert await backend.read_note("n.md") is None
        assert backend._store.winner(chunk)["data"] == "first"
        assert not backend._store._chunk_path(chunk).exists()
        backend._object_storage._objects[file_name(1)] = journal("~" + chunk + "\x1fthird\n", note)
        await backend.refresh(force=True)
        assert (await backend.read_note("n.md"))["text"] == "first"
        assert not backend._store._chunk_path(chunk).exists()
    finally:
        await backend.close()


async def test_a_chunk_whose_data_holds_a_lone_utf16_unit_does_not_stop_the_file(tmp_path):
    # The fourth-round reviews' case. A JSON record carries the unit as an
    # escape and a device holds the chunk and the metadata after it. The chunk
    # is held as a document; nothing is encoded as a file, so nothing fails
    # between the two commits and a retry has nothing left to do.
    backend, storage = await write_backend(tmp_path)
    chunk = chunk_id_for("lone")
    try:
        frames = (json.dumps({"_id": chunk, "_rev": "1-x", "type": "leaf", "data": "\ud800"}) + "\n"
                  + json.dumps({"_id": "n.md", "_rev": "1-a", "type": "plain", "path": "n.md",
                                "children": [chunk]}) + "\n").encode("utf-8")
        backend._object_storage._objects[file_name(0)] = deflate_journal(frames)
        await backend.refresh(force=True)
        assert backend._store.winner(chunk)["data"] == "\ud800"
        assert backend._store.winner("n.md")["_rev"] == "1-a"
        assert backend._store.processed(file_name(0))
        assert not backend._store._chunk_path(chunk).exists()
        await backend.refresh(force=True)
        assert [meta["path"] for meta in await backend.list_notes()] == ["n.md"]
    finally:
        await backend.close()


async def test_a_write_over_a_note_with_a_deep_field_publishes(tmp_path):
    # A stored body may hold a field nested as deep as the decoder admits. The
    # document a save publishes is built from the file alone, as a device
    # builds it: the base gives its revision and its creation time, and the
    # deep field is left where it is, in the stored body, without a copy of
    # it being made.
    backend, storage = await write_backend(tmp_path)
    try:
        deep = "x"
        for _ in range(505):
            deep = [deep]
        backend._store.apply_journal("seed", {}, [
            {"_id": "n.md", "_rev": "1-a", "type": "plain", "path": "n.md", "children": [],
             "data": "old", "extra": deep}])
        await backend.write_note("n.md", "new")
        record = published_records(storage)[0]
        assert record["_revisions"]["ids"][1:] == ["a"]
        assert "extra" not in record and "data" not in record
        assert set(record) == {"_id", "_rev", "_revisions", "path", "ctime", "mtime", "size", "type",
                               "children", "eden"}
        assert (await backend.read_note("n.md"))["text"] == "new"
    finally:
        await backend.close()


async def test_revision_deleted_chunk_is_missing_for_readers_and_writers(tmp_path):
    backend, _, _ = await tombstoned(tmp_path)
    try:
        discarded = chunk_id_for("discarded")
        backend._store.apply_journal("chunk", {}, [
            {"_id": discarded, "_rev": "1-x", "type": "leaf", "data": "discarded", "_deleted": True}])
        backend._store.apply_journal("note", {}, [
            {"_id": "m.md", "_rev": "1-m", "type": "plain", "path": "m.md", "children": [discarded]}])
        with pytest.raises(StorageError):
            await backend.read_note("m.md")
        with pytest.raises(StorageError):
            # Referencing that chunk again would publish a note no device can read.
            await backend.write_note("k.md", "discarded", create=True)
    finally:
        await backend.close()


# -- A field beyond every double -----------------------------------------------


@pytest.mark.parametrize("field", ["x", "ctime"])
@pytest.mark.parametrize("operation", ["save", "copy", "rename", "delete"])
async def test_a_number_beyond_every_double_is_written_as_a_device_writes_it(tmp_path, operation, field):
    # A field beyond every double is held as its record arrived, JSON.parse's Infinity,
    # and written as a device writes it, JSON.stringify making it null: a deletion puts
    # the stored object as it is with the flag set, and the journal has null for the
    # number. Saving, copying, renaming and deleting such a note succeed; the record
    # published carries null, and the peer's own state, fed from that record as any
    # device's is, holds null. The answer is built from the published record too: a
    # timestamp that was Infinity is null there and no longer fails it.
    backend, storage = await write_backend(tmp_path)
    try:
        storage._objects[file_name(0)] = deflate_journal((
            '{"_id":"n.md","_rev":"1-a","type":"plain","path":"n.md","children":[],"%s":1e400,'
            '"_revisions":{"start":1,"ids":["a"]}}\n' % field).encode())
        await backend.refresh(force=True)
        assert backend._store.winner("n.md")[field] == math.inf
        if operation == "save":
            await backend.write_note("n.md", "new")
            path = "n.md"
        elif operation == "copy":
            await backend.copy_note("n.md", "c.md")
            path = "c.md"
        elif operation == "rename":
            await backend.rename_note("n.md", "r.md")
            path = "r.md"
        else:
            await backend.delete_note("n.md")
            path = "n.md"
        name, blob = storage.put_calls[-1]
        journal = parse_journal(inflate_journal(blob), name=name)
        # A rename publishes the destination and the retired source together.
        if field == "ctime":
            # The base's creation time is kept, as the file's would be; written, it is null.
            assert [doc.get("ctime", "absent") for doc in journal.docs] == [None] * len(journal.docs)
        elif operation == "delete":
            # A deletion puts the stored object as it is: the number is written null.
            assert [doc.get("x", "absent") for doc in journal.docs] == [None]
        else:
            # A device builds the saved, copied or renamed document from the file alone: the
            # base gives its revision and nothing else, so the field is not carried at all. A
            # rename retires its source by a deletion, which puts the stored object as it is.
            assert "x" not in journal.docs[0]
            assert all(doc.get("x", "absent") is None for doc in journal.docs[1:])
            assert "x" not in backend._store.winner(path)
        if operation == "delete":
            assert await backend.read_note("n.md") is None
            # The plugin's deleter marks the object by its type, as it read it.
            assert _js_truthy(journal.docs[0].get("deleted")) or _js_truthy(journal.docs[0].get("_deleted"))
        else:
            note = await backend.read_note(path)
            assert note["text"] is not None
            if field == "ctime":
                # A timestamp that was Infinity is null in the record, and 0 in the answer.
                assert backend._store.winner(path)["ctime"] is None
                assert (await backend.get_meta(path))["ctime"] == 0
    finally:
        await backend.close()


# -- A chunk a release before chunk documents held as a file only ----------------


def soft_deleted_over_a_legacy_chunk(backend, content=b"legacy body"):
    chunk = chunk_id_for("legacy")
    if content is not None:
        chunk_file = backend._store._chunk_path(chunk)
        chunk_file.parent.mkdir(parents=True, exist_ok=True)
        chunk_file.write_bytes(content)
    backend._store.apply_journal("old", {}, [{"_id": "n.md", "_rev": "1-a", "type": "plain", "path": "n.md",
                                               "children": [chunk], "deleted": True,
                                               "_revisions": {"start": 1, "ids": ["a"]}}])
    return chunk


@pytest.mark.parametrize("content", [b"legacy body", None, b"\xff\xfe not utf-8"], ids=["readable", "missing", "unreadable"])
@pytest.mark.parametrize("operation", ["recreate", "copy", "rename"])
async def test_a_deleted_note_whose_chunks_are_legacy_files_is_written_over_as_any_note(tmp_path, operation, content):
    # The peer holds a chunk a release before chunk documents wrote as a file alone; the
    # device holds it as a chunk document. A soft-deleted note that names it is written over
    # as any note. Where the file reads, the entry's content reads and the save names the
    # deleted revision as its base (fixture: the save over `logical-deletion`); where the file
    # is missing or does not read, the content does not read and the save names no revision of
    # its own — the plugin's writer then writes with the one a raw get supplies, as a legacy
    # store does, which is that same revision (fixture: `logical-deletion-eden-null`).
    backend, storage = await write_backend(tmp_path)
    try:
        chunk = soft_deleted_over_a_legacy_chunk(backend, content)
        assert backend._store._tree(chunk) is None
        assert backend._store._content_reads(backend._store.winner("n.md")) is (content == b"legacy body")
        if operation == "recreate":
            result = await backend.write_note("n.md", "new", create=True, overwrite=True)
            path = "n.md"
        else:
            await backend.write_note("keep.md", "text", create=True)
            await getattr(backend, f"{operation}_note")("keep.md", "n.md", overwrite=True)
            path, result = "n.md", await backend.get_meta("n.md")
        # The last journal published: a copy or a rename published the note it moved first.
        record = parse_journal(inflate_journal(storage.put_calls[-1][1])).docs[0]
        assert record["_id"] == "n.md" and record["_revisions"]["ids"][1:] == ["a"]
        assert named_as_a_uuid(record["_rev"]) and (await backend.read_note("n.md"))["text"] in ("new", "text")
    finally:
        await backend.close()



# -- An integer a device's numbers cannot hold exactly --------------------------


@pytest.mark.parametrize("given, written", [(2**53 + 1, 2**53), (2**53 + 3, 2**53 + 4), (2**60 + 1, 2**60),
                                           (2**53, 2**53), (10**20, 10**20), (10**400, None)])
async def test_an_integer_a_devices_numbers_cannot_hold_is_written_as_the_double_they_hold(tmp_path, given, written):
    # A device holds a number as a double: its JSON.parse rounds an integer to the nearest
    # one and gives Infinity beyond every double, which JSON.stringify writes null. The
    # journal's decoder reads a number as a device does, so a record published with the
    # integer exact did not read back as it was written: the publication was uploaded and
    # then reported as of unknown outcome, and not applied here.
    backend, storage = await write_backend(tmp_path)
    try:
        result = await backend.write_note("n.md", "x", create=True, mtime=given)
        record = parse_journal(inflate_journal(storage.put_calls[-1][1])).docs[0]
        assert len(storage.put_calls) == 1 and record["mtime"] == written
        assert isinstance(record["mtime"], int if written is not None else type(None))
        assert backend._store.winner("n.md")["mtime"] == written
        assert result["mtime"] == (written if written is not None else 0)
    finally:
        await backend.close()

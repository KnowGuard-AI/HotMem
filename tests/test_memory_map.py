import json

import pytest

from hotmem.db import MemoryDB
from hotmem.events import update_memory_record
from hotmem.interchange.delta import apply_delta, produce_delta
from hotmem.interchange.fingerprint import lineage_record_fingerprint
from hotmem.interchange.hydrate import hydrate_package
from hotmem.interchange.package import write_package
from hotmem.memory_map import MapRequest, memory_map, retain_map_reference
from hotmem.snapshot import hydrate
from hotmem.snapshot.reader import verify_manifest
from hotmem.snapshot.writer import write_snapshot_v2
from hotmem.swap import add_memory
from hotmem.walk import set_links


def view(db, root, **kw):
    return memory_map(db, MapRequest(seed_id=root, **kw))


def test_summary_graph_precedes_optional_content(tmp_db):
    tmp_db.insert(
        "root", "demo", "a" * 1500, b"", fact_summary="short", related_memories='["leaf"]'
    )
    tmp_db.insert("leaf", "demo", "ok", b"")
    result = view(tmp_db, "root", max_bytes=1800, hydrate_content=True)
    assert result["termination"] == "max_bytes" and result["used"]["bytes"] <= 1800
    assert result["omitted"] == [{"from": "root", "reason": "max_bytes"}]
    assert [n["summary"] for n in result["nodes"]] == ["short", "ok"]


def test_local_ranges_and_budgets(tmp_db, tmp_path):
    import hashlib

    path = tmp_path / "source.txt"
    tmp_db.insert(
        "file",
        "demo",
        "summary",
        b"",
        memory_type="file",
        source_uri="source.txt",
        byte_offset=1,
        byte_length=4,
        source_checksum=hashlib.sha256(b"test").hexdigest(),
    )
    baseline = view(tmp_db, "file")
    assert baseline["complete"] and baseline["used"]["hydrate_bytes"] == 0
    for data, reason in [
        (None, "missing_file"),
        (b"-te", "truncated"),
        (b"-fail", "checksum_mismatch"),
    ]:
        if data:
            path.write_bytes(data)
        result = view(tmp_db, "file", verify_provenance=True, hydrate_content=True)
        assert result["omitted"][0]["reason"] == reason and not result["complete"]
        assert result["nodes"][0]["summary"] == "summary" and "content" not in result["nodes"][0]
    path.write_bytes(b"-test-extra")
    verified = view(tmp_db, "file", verify_provenance=True)
    assert (
        verified["nodes"][0]["verification"] == "verified" and "content" not in verified["nodes"][0]
    )
    assert verified["state_fingerprint"] == baseline["state_fingerprint"]
    assert view(tmp_db, "file", hydrate_content=True)["nodes"][0]["content"] == "test"
    limited = view(tmp_db, "file", hydrate_content=True, max_hydrate_bytes=3)
    assert limited["termination"] == "max_hydrate_bytes" and limited["used"]["hydrate_bytes"] == 0


@pytest.mark.parametrize(
    "uri,reason",
    [("https://example.invalid/x", "nonlocal_source"), ("../external", "outside_mount")],
)
def test_confinement(tmp_db, uri, reason):
    tmp_db.insert("file", "demo", "summary", b"", memory_type="file", source_uri=uri, byte_length=4)
    result = view(tmp_db, "file", hydrate_content=True)
    assert result["omitted"][0]["reason"] == reason and not result["used"]["hydrate_bytes"]


def test_retention_is_explicit(tmp_db, diamond):
    r = diamond[0]
    expected = lineage_record_fingerprint(tmp_db.get_memory(r))
    fp = view(tmp_db, r)["state_fingerprint"]
    kwargs = dict(expected=expected, state_fingerprint=fp, producer="fixture", confidence=0.5)
    before = len(tmp_db.query_events())
    retain_map_reference(tmp_db, r, **kwargs)
    with pytest.raises(ValueError, match="stale"):
        retain_map_reference(tmp_db, r, **kwargs)
    assert len(tmp_db.query_events()) == before + 1
    item = view(tmp_db, r)["nodes"][0]["annotations"]["namespaces"]["org.hotmem.map-references"][0]
    assert (
        item["source_state_fingerprint"] == fp
        and item["recorded_at"]
        and item["producer"] == "fixture"
    )


@pytest.fixture
def diamond(tmp_db):
    r, z, a, end = [
        add_memory(tmp_db, "map", text)[0] for text in ("launch", "zulu", "alpha", "finish")
    ]
    for mid, targets in [(r, [z, a]), (z, [end]), (a, [end]), (end, [r])]:
        set_links(
            tmp_db,
            mid,
            expected=lineage_record_fingerprint(tmp_db.get_memory(mid)),
            related_memories=targets,
        )
    return r, z, a, end


def test_diamond(tmp_db, diamond):
    r, z, a, end = diamond
    result = view(tmp_db, r)
    assert result["complete"]
    assert [n["id"] for n in result["nodes"]] == list(diamond)
    assert result["nodes"][-1]["path"] == [r, z, end]
    assert [(e["from"], e["to"], e["visit"]) for e in result["edges"]] == [
        (r, z, "first"),
        (r, a, "first"),
        (z, end, "first"),
        (a, end, "repeat"),
        (end, r, "cycle"),
    ]
    again = view(tmp_db, r)
    assert again["used"]["cache_hits"] == 4
    assert result["state_fingerprint"] == again["state_fingerprint"]
    assert memory_map(tmp_db, MapRequest(query="launch", max_seeds=1))["seed_ids"] == [r]
    for field, value in [("max_depth", 1), ("max_nodes", 2), ("max_edges", 2), ("max_bytes", 1024)]:
        limited = view(tmp_db, r, **{field: value})
        assert not limited["complete"] and limited["termination"] == field
        assert limited["truncated"] and limited["used"]["bytes"] <= limited.get(
            field, MapRequest(**{field: value}, seed_id=r).max_bytes
        )
        ids = {n["id"] for n in limited["nodes"]}
        assert all(e["to"] in ids and e["from"] in ids for e in limited["edges"])


def test_projection_and_scope(tmp_db, diamond):
    r, z, a, end = diamond
    foreign = add_memory(tmp_db, "map", "alpha", namespace="outside")[0]
    update_memory_record(tmp_db, end, promotion_state="ARCHIVED")
    item = {
        "id": "claim",
        "target_memory_id": a,
        "confidence": 0.8,
        "producer": "example",
        "recorded_at": "2026-10-01T00:00:00Z",
        "evidence": [{"memory_id": "missing"}],
    }
    meta = {
        "annotations": {
            "schema_version": 1,
            "namespaces": {
                "org.hotmem.relationships": [
                    item,
                    {"id": "z.md", "producer": "okf", "target_memory_id": z},
                    {"id": "gone", "producer": "okf", "target_memory_id": None},
                ]
            },
        }
    }
    update_memory_record(
        tmp_db, r, parent_memory=z, related_memories=[foreign, z, z, end], metadata=meta
    )
    result = view(tmp_db, r)
    assert [e["relation_type"] for e in result["edges"]] == [
        "parent",
        "related",
        "explicit_annotation",
        "source_link",
    ]
    assert result["edges"][2]["recorded_at"] == item["recorded_at"]
    assert {d["reason"] for d in result["unresolved"]} == {
        "unresolved_source",
        "dangling_evidence",
        "duplicate",
    }
    assert foreign not in json.dumps(result) and end not in json.dumps(result)
    assert view(tmp_db, r, include_archived=True)["used"]["nodes"] == 4
    meta["annotations"]["namespaces"]["org.hotmem.relationships"].append(item)
    tmp_db.update_metadata_json(r, json.dumps(meta))
    assert view(tmp_db, r)["unresolved"][0]["reason"] == "conflict"


def test_portable_cache_and_snapshot(tmp_db, tmp_path, diamond):
    r, z, a, end = diamond
    unknown = {
        "schema_version": 1,
        "namespaces": {"org.external.future": [{"id": "v1", "opaque": [1, {"k": "v"}]}]},
    }
    update_memory_record(tmp_db, r, metadata={"annotations": unknown})
    write_snapshot_v2(tmp_db, tmp_path / "snap")
    write_package(tmp_db, tmp_path / "base")
    before = tmp_db._conn.total_changes, tmp_db.event_log_bounds(), tmp_db.fingerprint()
    first = view(tmp_db, r)
    assert first["nodes"][0]["annotations"] == unknown
    assert before == (tmp_db._conn.total_changes, tmp_db.event_log_bounds(), tmp_db.fingerprint())
    write_snapshot_v2(tmp_db, tmp_path / "again")
    assert (
        verify_manifest(tmp_path / "snap").snapshot_id
        == verify_manifest(tmp_path / "again").snapshot_id
    )
    set_links(tmp_db, r, expected=lineage_record_fingerprint(tmp_db.get_memory(r)), parent_memory=a)
    updated = view(tmp_db, r)
    assert updated["state_fingerprint"] != first["state_fingerprint"]
    produce_delta(tmp_db, tmp_path / "base", tmp_path / "delta")
    for name, restore in [("snap", hydrate), ("base", hydrate_package)]:
        receiver = MemoryDB(tmp_path / f"{name}.sqlite")
        try:
            restore(receiver, tmp_path / name)
            replica = view(receiver, r)
            assert replica["nodes"] == first["nodes"] and replica["edges"] == first["edges"]
            assert replica["state_fingerprint"] == first["state_fingerprint"]
            apply_delta(receiver, tmp_path / "delta")
            assert view(receiver, r)["state_fingerprint"] == updated["state_fingerprint"]
        finally:
            receiver.close()

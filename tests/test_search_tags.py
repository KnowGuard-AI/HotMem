"""Tag filtering and reserved result slots in search (#113).

The KnowB Lucid Loop spike (attention experiment) found the released ranker
places a near-verbatim, high-importance tangent above a pinned anchor and a
critical correction, because callers had no way to tell HotMem which items
must be shown. ``reserve_tags`` is a deterministic placement rule for that:
it never changes scores, and without it ranking is byte-identical.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hotmem.db import MemoryDB
from hotmem.embed import embed_text, pack_embedding
from hotmem.search import search_memories
from hotmem.server import create_app


def _add(db: MemoryDB, id: str, text: str, *, tags=(), importance=0.5, namespace=""):
    db.insert(
        id=id,
        identifier=id,
        fact_text=text,
        embedding=pack_embedding(embed_text(text)),
        importance=importance,
        namespace=namespace,
        tags=json.dumps(list(tags)),
    )


# The spike's development loop, labels expressed as tags.
LOOP = [
    ("anchor", "Glass harmonics walkthrough anchor at 02:14", ["pinned"], 0.5),
    ("trace", "Comparison of the two resonance traces at 02:14", [], 0.5),
    ("correction", "Calibration correction: the fixture position has changed", ["critical"], 0.5),
    ("tangent", "Glass resonance trace for harmonic peaks calibration discussion", [], 0.9),
    ("noise", "Walkthrough title typography options", [], 0.5),
]
QUERY = "glass resonance trace for harmonic peaks calibration"


@pytest.fixture
def loop_db(tmp_db: MemoryDB) -> MemoryDB:
    for id, text, tags, importance in LOOP:
        _add(tmp_db, id, text, tags=tags, importance=importance)
    return tmp_db


def _ids(rows):
    return [row["memory_id"] for row in rows]


def test_released_ranking_misses_the_critical_cue(loop_db):
    top = _ids(search_memories(loop_db, QUERY, top_k=3))
    assert top[0] == "tangent"
    assert "correction" not in top


def test_reserved_tags_take_the_first_slots_in_score_order(loop_db):
    rows = search_memories(loop_db, QUERY, top_k=3, reserve_tags=["critical", "pinned"])
    top = _ids(rows)
    assert set(top[:2]) == {"correction", "anchor"}
    assert [row["reserved"] for row in rows] == [True, True, False]
    # Scores are reported unchanged; reservation is placement only.
    plain = {r["memory_id"]: r["score"] for r in search_memories(loop_db, QUERY, top_k=5)}
    assert all(row["score"] == plain[row["memory_id"]] for row in rows)
    # Reserved rows keep their own relative score order.
    assert rows[0]["score"] >= rows[1]["score"]


def test_reserved_rows_are_capped_by_top_k(loop_db):
    rows = search_memories(loop_db, QUERY, top_k=1, reserve_tags=["critical", "pinned"])
    assert len(rows) == 1 and rows[0]["reserved"] is True


def test_without_new_options_ranking_and_shape_are_unchanged(loop_db):
    baseline = search_memories(loop_db, QUERY, top_k=5)
    again = search_memories(loop_db, QUERY, top_k=5, tags=None, reserve_tags=None)
    assert baseline == again
    assert all("reserved" not in row for row in baseline)


def test_tags_filter_keeps_any_matching_tag(loop_db):
    rows = search_memories(loop_db, QUERY, top_k=5, tags=["pinned", "critical"])
    assert set(_ids(rows)) == {"anchor", "correction"}


def test_reserved_rows_still_obey_other_filters(tmp_db):
    _add(tmp_db, "mine", "calibration correction mine", tags=["critical"], namespace="a")
    _add(tmp_db, "theirs", "calibration correction theirs", tags=["critical"], namespace="b")
    rows = search_memories(tmp_db, "calibration", top_k=5, namespace="a", reserve_tags=["critical"])
    assert _ids(rows) == ["mine"]
    rows = search_memories(
        tmp_db, "calibration", top_k=5, min_score=0.99, reserve_tags=["critical"]
    )
    assert rows == []


@pytest.mark.parametrize(
    "bad",
    ["critical", [""], ["  "], [1], ["t"] * 33],
)
def test_invalid_tag_lists_are_rejected(loop_db, bad):
    with pytest.raises(ValueError):
        search_memories(loop_db, QUERY, reserve_tags=bad)
    with pytest.raises(ValueError):
        search_memories(loop_db, QUERY, tags=bad)


def test_http_search_accepts_tags_and_reserve_tags(tmp_path: Path):
    app = create_app(db_path=tmp_path / "api.sqlite")
    with TestClient(app) as client:
        for id, text, tags, importance in LOOP:
            resp = client.post(
                "/v1/add",
                json={"identifier": id, "fact": text, "tags": tags, "importance": importance},
            )
            assert resp.status_code == 200, resp.text
        resp = client.post(
            "/v1/search",
            json={"query": QUERY, "top_k": 3, "reserve_tags": ["critical", "pinned"]},
        )
        assert resp.status_code == 200, resp.text
        rows = resp.json()["memories"]
        assert {rows[0]["identifier"], rows[1]["identifier"]} == {"correction", "anchor"}
        assert rows[0]["reserved"] is True and rows[2]["reserved"] is False

        resp = client.post("/v1/search", json={"query": QUERY, "tags": ["pinned"]})
        assert [row["identifier"] for row in resp.json()["memories"]] == ["anchor"]

        resp = client.post("/v1/search", json={"query": QUERY, "tags": ["t"] * 33})
        assert resp.status_code == 422


@pytest.mark.parametrize("bad", [[""], ["  "], "pinned"])
def test_http_search_rejects_malformed_tags_with_422(tmp_path: Path, bad):
    app = create_app(db_path=tmp_path / "api.sqlite")
    with TestClient(app) as client:
        for field in ("tags", "reserve_tags"):
            resp = client.post("/v1/search", json={"query": QUERY, field: bad})
            assert resp.status_code == 422, (field, resp.status_code)

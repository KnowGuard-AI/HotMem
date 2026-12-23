import json

import pytest

from hotmem.db import MemoryDB
from hotmem.importers.okf import iter_okf_records
from hotmem.interchange.fingerprint import lineage_record_fingerprint
from hotmem.swap import add_memory
from hotmem.walk import set_links


@pytest.fixture
def store(tmp_path):
    db = MemoryDB(tmp_path / "links.sqlite")
    try:
        yield db
    finally:
        db.close()


def test_link_precondition_and_event(store):
    a, b, c = [add_memory(store, "demo", text)[0] for text in ("one", "two", "three")]
    foreign = add_memory(store, "demo", "two", namespace="other")[0]
    before = lineage_record_fingerprint(store.get_memory(a))
    count = len(store.query_events())
    after = set_links(store, a, expected=before, parent_memory=b, related_memories=[c])
    assert before != after
    with pytest.raises(ValueError, match="stale"):
        set_links(store, a, expected=before)
    for links in ([a], [b, b], [foreign], ["unknown"], [b] * 65):
        with pytest.raises(ValueError):
            set_links(store, a, expected=after, related_memories=links)
    assert store.get_memory(a)["parent_memory"] == b
    assert json.loads(store.get_memory(a)["related_memories"]) == [c]
    assert len(store.query_events()) == count + 1
    set_links(store, a, expected=after)
    assert store.get_memory(a)["parent_memory"] == ""


def test_opt_in_bundle_forward_resolution(tmp_path):
    for name, body in [("a", "[later](b.md) [missing](c.md)"), ("b", "target")]:
        (tmp_path / f"{name}.md").write_text(f"---\ntype: concept\n---\n{body}\n")
    original = list(iter_okf_records(tmp_path))
    a, b = iter_okf_records(tmp_path, resolve_links=True)
    assert original[0]["metadata"] == {"okf": a["metadata"]["okf"]}
    items = a["metadata"]["annotations"]["namespaces"]["org.hotmem.relationships"]
    assert [(i["id"], i["target_memory_id"]) for i in items] == [("b", b["id"]), ("c", None)]
    assert "[missing](c.md)" in a["fact_text"]

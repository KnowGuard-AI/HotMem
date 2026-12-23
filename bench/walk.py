"""Local, synthetic ID walks. Run with `uv run python bench/walk.py`."""

import json
import logging
import platform
import statistics
import tempfile
import time
import tracemalloc
from contextlib import closing
from pathlib import Path

from hotmem.db import MemoryDB
from hotmem.walk import WalkRequest, memory_walk


def measure(db, depth, width):
    for level in range(depth + 1):
        links = [f"n{level + 1}_{i}" for i in range(width)] if level < depth else []
        for i in range(width if level else 1):
            mid = f"n{level}_{i}"
            db.insert(
                mid,
                "walk",
                mid,
                b"",
                content_hash=mid,
                related_memories=json.dumps(links),
                _commit=False,
            )
    db.commit()
    request = WalkRequest(seed_id="n0_0", random_seed=7, max_steps=64, max_nodes=65, max_edges=256)
    queries = []
    db._conn.set_trace_callback(queries.append)
    result = memory_walk(db, request)
    db._conn.set_trace_callback(None)
    selects = [sql for sql in queries if sql.lstrip().startswith("SELECT")]
    assert result["termination"] == "dead_end" and result["used"]["steps"] == depth
    assert len(selects) == depth + 1
    for sql in set(selects):
        assert not any(
            "SCAN memories" in row[3] for row in db._conn.execute("EXPLAIN QUERY PLAN " + sql)
        )
    times = []
    for _ in range(100):
        start = time.perf_counter()
        run = memory_walk(db, request)
        times.append(1000 * (time.perf_counter() - start))
        assert run["state_fingerprint"] == result["state_fingerprint"]
    tracemalloc.start()
    memory_walk(db, request)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    print(
        depth,
        width,
        result["used"]["nodes"],
        result["used"]["edges"],
        len(selects),
        round(statistics.median(times), 3),
        round(sorted(times)[94], 3),
        peak,
        "disabled",
    )


if __name__ == "__main__":
    logging.disable(logging.INFO)
    print(platform.system(), platform.machine(), platform.python_version())
    print("depth width visited examined selects p50_ms p95_ms peak_python_bytes adjacency_cache")
    with tempfile.TemporaryDirectory() as tmp:
        for depth, width in [(3, 1), (12, 8), (32, 1), (4, 64)]:
            with closing(MemoryDB(Path(tmp) / f"{depth}-{width}.sqlite")) as db:
                measure(db, depth, width)

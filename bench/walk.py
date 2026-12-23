"""Local, synthetic ID walks. Run with `uv run python bench/walk.py`."""

import argparse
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
from hotmem.memory_map import MapRequest, memory_map
from hotmem.walk import WalkRequest, memory_walk


def measure(db, depth, width, deep=False):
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
    run_engine = memory_map if deep else memory_walk
    request = (
        MapRequest(seed_id="n0_0", max_edges=1000, hydrate_content=True)
        if deep
        else WalkRequest(seed_id="n0_0", random_seed=7, max_steps=64, max_nodes=65, max_edges=256)
    )
    queries = []
    db._conn.set_trace_callback(queries.append)
    result = run_engine(db, request)
    db._conn.set_trace_callback(None)
    selects = [sql for sql in queries if sql.lstrip().startswith("SELECT")]
    if deep:
        assert result["complete"] and result["used"]["nodes"] == 1 + depth * width
    else:
        assert result["termination"] == "dead_end" and result["used"]["steps"] == depth
    assert len(selects) == depth + 1
    for sql in set(selects):
        assert not any(
            "SCAN memories" in row[3] for row in db._conn.execute("EXPLAIN QUERY PLAN " + sql)
        )
    times = []
    for _ in range(100):
        start = time.perf_counter()
        run = run_engine(db, request)
        times.append(1000 * (time.perf_counter() - start))
        assert run["state_fingerprint"] == result["state_fingerprint"]
    tracemalloc.start()
    run_engine(db, request)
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
        run["used"].get("hydrate_bytes", 0),
        result["used"].get("cache_misses", "disabled"),
        run["used"].get("cache_hits", "disabled"),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--map", action="store_true")
    deep = parser.parse_args().map
    logging.disable(logging.INFO)
    print(platform.system(), platform.machine(), platform.python_version())
    print(
        "depth width visited examined selects p50_ms p95_ms peak_python_bytes "
        "hydrated cold_miss warm_hit"
    )
    with tempfile.TemporaryDirectory() as tmp:
        for depth, width in (
            [(1, 4), (1, 64), (3, 20)] if deep else [(3, 1), (12, 8), (32, 1), (4, 64)]
        ):
            with closing(MemoryDB(Path(tmp) / f"{depth}-{width}.sqlite")) as db:
                measure(db, depth, width, deep)

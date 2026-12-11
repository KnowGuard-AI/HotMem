"""Start-up, memory, latency and ranking qualification per embedder (#113).

The v0.2.8 default embedder changed from hash to the pinned potion-base-8M
model (#158). This harness measures what that costs and changes, against the
same workload, before the release is cut:

- cold start: spawn ``hotmem serve --mount`` until ``/v1/health`` answers
- resident memory of the serving process after load and warm searches
- warm search latency over one keep-alive HTTP client
- ranking on two labelled synthetic loops (from the KnowB Lucid Loop spike):
  useful items in the top three, missed critical cues and missing pins, for
  plain ranking and with ``reserve_tags``

Usage:
    uv run python bench/semantic_default/run_bench.py [--embedder hash] \
        [--embedder local-semantic] [--out results.json]

An embedder whose model is not provisioned is recorded as not run, never
substituted. Only ``hotmem model fetch`` downloads the pinned model.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

import hotmem
from hotmem.client import HotMemClient

HERE = Path(__file__).parent
FIXTURE = HERE / "attention-fixture.json"
RESERVE = ["critical", "pinned"]
COLD_RUNS = 5
WARM_SAMPLES = 100
SERVE = [sys.executable, "-c", "from hotmem.cli import main; main()", "serve"]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(p / 100 * (len(ordered) - 1))))
    return round(ordered[index], 3)


def _rss_mib(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True)
    return round(int(out.stdout.strip() or 0) / 1024, 3)


class Server:
    """One ``hotmem serve --mount`` process with the given embedder."""

    def __init__(self, mount: Path, embedder: str, env: dict[str, str]):
        self.mount, self.embedder, self.env = mount, embedder, env
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self.start_ms = 0.0

    def __enter__(self) -> Server:
        self.mount.parent.mkdir(parents=True, exist_ok=True)
        log = (self.mount.parent / f"{self.mount.name}.log").open("ab")
        started = time.perf_counter()
        self.proc = subprocess.Popen(
            [*SERVE, "--mount", str(self.mount), "--port", str(self.port)]
            + ["--host", "127.0.0.1", "--embedder", self.embedder, "--reranker", "none"],
            stdout=log,
            stderr=log,
            env=self.env,
        )
        self.log = log
        deadline = started + 60
        try:
            while time.perf_counter() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"serve exited; see {log.name}")
                try:
                    if httpx.get(self.url + "/v1/health", timeout=0.2).status_code == 200:
                        self.start_ms = (time.perf_counter() - started) * 1000
                        return self
                except httpx.HTTPError:
                    time.sleep(0.01)
            raise TimeoutError("serve did not become healthy")
        except BaseException:
            # __exit__ does not run when __enter__ fails: stop the child here.
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if getattr(self, "log", None) is not None:
            self.log.close()


def _score(rows: list[dict[str, Any]], case: dict[str, Any]) -> dict[str, Any]:
    events = {e["id"]: e for e in case["events"]}
    top = [row["identifier"] for row in rows[:3]]
    return {
        "top": top,
        "useful_in_top_three": len(set(top) & set(case["useful"])),
        "missed_critical": sorted(
            key
            for key, e in events.items()
            if e.get("critical") and key in top_ids(case) and key not in top
        ),
        "missing_pins": sorted(
            key
            for key, e in events.items()
            if e.get("pinned") and key in top_ids(case) and key not in top
        ),
    }


def top_ids(case: dict[str, Any]) -> set[str]:
    """Events that reach HotMem: private and withdrawn items are filtered first."""
    return {e["id"] for e in case["events"] if not (e.get("private") or e.get("withdrawn"))}


def _tags(event: dict[str, Any]) -> list[str]:
    return [tag for tag in ("critical", "pinned") if event.get(tag)]


def measure(embedder: str, env: dict[str, str], root: Path) -> dict[str, Any]:
    cold = []
    for run in range(COLD_RUNS):
        with Server(root / f"cold-{run}", embedder, env) as server:
            cold.append(server.start_ms)

    fixture = json.loads(FIXTURE.read_text())
    ranking: dict[str, Any] = {}
    warm: list[float] = []
    with Server(root / "warm", embedder, env) as server:
        with HotMemClient(server.url) as client:
            for name, case in fixture.items():
                # One store, one case tag per loop; the tag filter keeps them apart.
                scope = [f"case-{name}"]
                for event in case["events"]:
                    if event["id"] not in top_ids(case):
                        continue
                    client._client.post(
                        "/v1/add",
                        json={
                            "identifier": event["id"],
                            "fact": event["text"],
                            "importance": event["importance"],
                            "tags": _tags(event) + scope,
                        },
                    ).raise_for_status()
                plain = client.search(case["query"], top_k=3, tags=scope)
                reserved = client.search(case["query"], top_k=3, tags=scope, reserve_tags=RESERVE)
                ranking[name] = {"plain": _score(plain, case), "reserved": _score(reserved, case)}
            query = fixture["development"]["query"]
            for _ in range(10):
                client.search(query, top_k=3)
            for _ in range(WARM_SAMPLES):
                started = time.perf_counter()
                client.search(query, top_k=3)
                warm.append((time.perf_counter() - started) * 1000)
        rss = _rss_mib(server.proc.pid)

    return {
        "status": "run",
        "cold_start_ms": {
            "samples": COLD_RUNS,
            "median": round(statistics.median(cold), 3),
            "max": round(max(cold), 3),
        },
        "warm_search_ms": {
            "samples": WARM_SAMPLES,
            "p50": _percentile(warm, 50),
            "p95": _percentile(warm, 95),
        },
        "serve_rss_mib": rss,
        "ranking": ranking,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--embedder", action="append", choices=["hash", "local-semantic"])
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    embedders = args.embedder or ["hash", "local-semantic"]

    env = {k: v for k, v in os.environ.items() if not k.startswith("HOTMEM_")}
    env["NO_COLOR"] = "1"
    results: dict[str, Any] = {
        "hotmem_version": getattr(hotmem, "__version__", "unknown"),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "workload": "two labelled synthetic loops; no network beyond loopback",
        "embedders": {},
    }
    with tempfile.TemporaryDirectory(prefix="hotmem-semantic-bench-") as tmp:
        for embedder in embedders:
            try:
                results["embedders"][embedder] = measure(embedder, env, Path(tmp) / embedder)
            except (RuntimeError, TimeoutError) as err:
                log = next(Path(tmp, embedder).glob("*.log"), None)
                detail = log.read_text()[-400:] if log else ""
                results["embedders"][embedder] = {
                    "status": "not run",
                    "reason": str(err),
                    "detail": detail,
                }
    text = json.dumps(results, indent=2)
    if args.out:
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()

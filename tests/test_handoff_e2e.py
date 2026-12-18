"""End-to-end acceptance flow for #101 — the automated showcase mirror.

One scripted pass over the whole contract, mirroring the acceptance
criteria: prepare from the fixture export, verify fail-closed, inspect the
criterion-11 report, hydrate a clean target atomically, retrieve the
resume brief and durable memories through the UNMODIFIED search path with
source ids visible, repeat hydration as a true no-op, prove the two modes
differ, prove tool entries are inert data, prove the secret never leaks
into any package artifact, and prove hydrated rows re-export through the
EXISTING interchange writer (no second source of truth).

Byte-stability goldens live in tests/golden/fixtures/handoff/ (payloads
committed verbatim; the manifest masks handoff_id/created_at/consent.at).
"""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hotmem.db import MemoryDB
from hotmem.events import EventType, query_events
from hotmem.handoff import EntryKind
from hotmem.handoff.hydrate import hydrate_handoff
from hotmem.handoff.package import prepare_handoff
from hotmem.handoff.verify import inspect_handoff, verify_handoff
from hotmem.interchange.hydrate import verify_package
from hotmem.interchange.package import write_package
from hotmem.search import search_memories

FIXTURE = Path(__file__).parent / "fixtures" / "codex_export"
GOLDEN = Path(__file__).parent / "golden" / "fixtures" / "handoff"
SHOWCASE = Path(__file__).resolve().parents[1] / "examples" / "handoff_showcase"
CHECKER = SHOWCASE / "check_claude_continuation.py"
CONSENT = "I consent to capturing this session for the handoff showcase."
SECRET_VALUE = "hotmem_sk_9f3d2c8b7a6e5f4d"


# ── Byte-stability goldens (AC 6, 12) ───────────────────────────────────────

# Fields the golden comparison masks because they vary per prepare or per
# release rather than describing package CONTENT. Masking hotmem_version is
# deliberate: it is producer metadata, changes on every version bump (the
# planned 0.2.5 release would otherwise fail CI), and is not part of the
# content-derived identity.
_VOLATILE_MANIFEST_FIELDS = {
    "handoff_id": "<uuid>",
    "created_at": "<ts>",
    "hotmem_version": "<producer-version>",
}


def _assert_matches_goldens(tmp_path):
    """Prepare from the fixture and assert it equals the committed goldens."""
    result = prepare_handoff(FIXTURE, tmp_path / "pkg", mode="resume", consent=CONSENT)
    pkg = Path(result.path)

    for name in ("session.jsonl", "memories.jsonl", "resume-brief.json"):
        assert (pkg / name).read_bytes() == (GOLDEN / name).read_bytes(), name

    actual = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    golden = json.loads((GOLDEN / "manifest.json").read_text(encoding="utf-8"))
    for manifest in (actual, golden):
        for field, sentinel in _VOLATILE_MANIFEST_FIELDS.items():
            manifest[field] = sentinel
        manifest["consent"]["at"] = "<ts>"
    assert actual == golden
    return result


def test_reprepare_matches_committed_goldens(tmp_path):
    _assert_matches_goldens(tmp_path)


def test_golden_comparison_ignores_producer_version(tmp_path, monkeypatch):
    """M3: a version bump must not break byte-stability goldens.

    hotmem_version is producer metadata, not package content: patching it to
    an arbitrary value must leave the golden comparison passing.
    """
    monkeypatch.setattr("hotmem.handoff.package._hotmem_version", lambda: "9.9.9-unreleased")
    result = _assert_matches_goldens(tmp_path)
    assert result.manifest["hotmem_version"] == "9.9.9-unreleased"


def test_golden_package_itself_verifies():
    """The committed golden (masked volatiles) remains a valid package."""
    verified = verify_handoff(GOLDEN)
    assert verified.entry_count == 11
    assert verified.memory_count == 2


# ── The full acceptance flow (AC 1-14 mirror) ──────────────────────────────


def test_full_handoff_flow(tmp_path):
    # 1. Prepare (resume) from the source export — explicit consent only.
    prepare_handoff(FIXTURE, tmp_path / "pkg", mode="resume", consent=CONSENT)

    # 2. Verify fail-closed before any target write.
    verified = verify_handoff(tmp_path / "pkg")
    assert verified.entry_count == 11

    # 3. Inspect reports the full criterion-11 field list.
    report = inspect_handoff(tmp_path / "pkg")
    for key in (
        "handoff_id",
        "package_id",
        "mode",
        "source",
        "target",
        "compatibility",
        "counts",
        "entries_by_kind",
        "files",
        "coverage",
        "limits",
        "created_at",
        "hotmem_version",
        "valid",
        "failure",
    ):
        assert key in report, f"criterion-11 field missing: {key}"

    # 4. Hydrate a clean target atomically.
    db = MemoryDB(str(tmp_path / "target.sqlite"))
    try:
        applied = hydrate_handoff(db, str(tmp_path / "pkg"))
        assert (applied.loaded, applied.invalid) == (3, 0)

        # 5. AC 9: retrieval through the normal search path, source ids visible.
        brief_hits = search_memories(db, "resume brief handoff showcase", top_k=5)
        brief = next(
            h
            for h in brief_hits
            if h.get("identifier") == "handoff/hotmem-showcase-planning/resume-brief"
        )
        assert "[source: cx-003]" in brief["content"]  # source ids visible
        assert "do not re-run" in brief["content"]

        decision_hits = search_memories(db, "canonical handoff package surfaces", top_k=5)
        assert decision_hits, "durable memory not retrievable"

        # 6. Repeat hydration is a true no-op; identical fingerprint.
        fingerprint = db.fingerprint()
        repeat = hydrate_handoff(db, str(tmp_path / "pkg"))
        assert repeat.already_applied and repeat.loaded == 0
        assert db.fingerprint() == fingerprint

        # 7. Exactly one handoff event; nothing else appeared.
        events = query_events(db, event_type=EventType.HANDOFF_APPLIED)
        assert events["count"] == 1
        assert events["events"][0]["payload"]["package_id"] == applied.package_id

        # 8. AC 12: hydrated rows re-export through the EXISTING interchange
        #    writer and the clone verifies — no second source of truth.
        write_package(db, tmp_path / "clone")
        clone = verify_package(tmp_path / "clone")
        assert clone.record_count == 3
    finally:
        db.close()


def test_modes_are_demonstrably_different(tmp_path):
    resume = prepare_handoff(FIXTURE, tmp_path / "resume", mode="resume", consent=CONSENT)
    archive = prepare_handoff(FIXTURE, tmp_path / "archive", mode="archive", consent=CONSENT)

    resume_entries = len(verify_handoff(tmp_path / "resume").stream_lines())
    archive_entries = len(verify_handoff(tmp_path / "archive").stream_lines())
    assert resume_entries == 11 < archive_entries == 12
    assert resume.package_id != archive.package_id
    assert inspect_handoff(tmp_path / "resume")["coverage"]["omitted_count"] == 7
    assert inspect_handoff(tmp_path / "archive")["coverage"]["omitted_count"] == 6


def test_tool_entries_are_inert_data(tmp_path):
    """AC 10: tool history is inspectable data; nothing is ever executed."""
    prepare_handoff(FIXTURE, tmp_path / "pkg", mode="archive", consent=CONSENT)
    entries = [
        json.loads(line)
        for line in (tmp_path / "pkg" / "session.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    tools = [e for e in entries if e["kind"] in (EntryKind.TOOL_CALL, EntryKind.TOOL_RESULT)]
    assert tools, "fixture must carry tool entries"
    for entry in tools:
        assert entry["executable"] is False
        assert entry["text"] and "subprocess" not in entry["text"].lower()

    # The brief renders the no-re-run marker above any tool line.
    brief = json.loads((tmp_path / "pkg" / "resume-brief.json").read_text(encoding="utf-8"))
    assert brief["text"].index("do not re-run") < brief["text"].index("- shell ")

    # Hydration inserts rows only — the store grows by memories + brief
    # and nothing beyond the handoff event ever appears in the log.
    db = MemoryDB(str(tmp_path / "t.sqlite"))
    try:
        result = hydrate_handoff(db, str(tmp_path / "pkg"))
        assert db.count() == result.loaded
        assert {e["event_type"] for e in query_events(db)["events"]} == {EventType.HANDOFF_APPLIED}
    finally:
        db.close()


def test_secret_never_appears_in_any_package_artifact(tmp_path):
    """AC 5: redacted values never reach any package — any file, any byte."""
    packages = []
    for mode in ("resume", "archive"):
        prepare_handoff(FIXTURE, tmp_path / mode, mode=mode, consent=CONSENT)
        packages.append(tmp_path / mode)
    for pkg in packages:
        for artifact in pkg.iterdir():
            assert SECRET_VALUE.encode() not in artifact.read_bytes(), f"leak in {artifact.name}"

    # In the archive package the redacted turn survives as a placeholder
    # (resume mode bounds that middle turn out with an omission record).
    session_text = (tmp_path / "archive" / "session.jsonl").read_text(encoding="utf-8")
    assert "[REDACTED:api_key]" in session_text
    assert "HOTMEM_API_KEY=" in session_text  # the name stays visible


@pytest.mark.parametrize("mode", ["resume", "archive"])
def test_inspect_json_is_script_friendly(tmp_path, mode):
    """The showcase runbook drives everything off inspect --json output."""
    prepare_handoff(FIXTURE, tmp_path / "pkg", mode=mode, consent=CONSENT)
    report = inspect_handoff(tmp_path / "pkg")
    # Round-trips through JSON cleanly (paths and None included).
    assert json.loads(json.dumps(report)) == report
    assert report["valid"] is True
    assert report["mode"] == mode


@pytest.fixture()
def continuation(tmp_path):
    """Public CLI envelope shapes (#14308, #4496); all values are local fixture data."""
    root = tmp_path / "pkg"
    prepare_handoff(SHOWCASE / "codex_export", root, mode="resume", consent=CONSENT)
    package = verify_handoff(root)
    db = MemoryDB(str(tmp_path / "target.sqlite"))
    try:
        hydrate_handoff(db, str(root))
        items = search_memories(db, "resume brief handoff showcase")
    finally:
        db.close()
    assert SECRET_VALUE not in json.dumps(items)
    call = {"type": "tool_use", "id": "a", "name": "mcp__hotmem__search_memories"}
    reply = {
        "type": "tool_result",
        "tool_use_id": "a",
        "content": [{"type": "text", "text": json.dumps({"memories": items})}],
    }
    answer = {
        "goal": (
            "Prepare the end-to-end session handoff showcase for HotMem issue #101: "
            "Codex session to HotMem handoff package to Claude resume."
        ),
        "next_action": "Wire the hotmem handoff CLI group after hydration and verification land.",
        "source_entry_id": "cx-006",
        "memory_identifier": "showcase/handoff-package-contract",
    }
    events = [
        {"type": "assistant", "message": {"content": [call]}},
        {"type": "user", "message": {"content": [reply]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(answer)},
    ]
    return package, events


@pytest.mark.parametrize("shape", ["blocks", "string"])
def test_continuation_accepts_grounded_recall(continuation, shape):
    package, events = continuation
    reply = events[1]["message"]["content"][0]
    if shape == "string":
        reply["content"] = reply["content"][0]["text"]
    assert (
        runpy.run_path(str(CHECKER))["check_stream"](map(json.dumps, events), package) == events[-1]
    )


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "claim",
        "missing",
        "order",
        "duplicate",
        "other_tool",
        "wrong_id",
        "error",
        "wrong_brief",
        "wrong_package",
        "budget",
        "denied",
        "truncated",
        "extra_result",
        "goal",
        "next_action",
        "source_entry_id",
        "memory_identifier",
    ],
)
def test_continuation_rejects_false_proof(continuation, case):
    package, events = continuation
    call = events[0]["message"]["content"][0]
    reply = events[1]["message"]["content"][0]
    result = events[-1]
    if case == "empty":
        events.clear()
    elif case == "claim":
        events = [result]
    elif case == "missing":
        del events[1]
    elif case == "order":
        events[0], events[1] = events[1], events[0]
    elif case == "duplicate":
        events.insert(0, events[0])
    elif case == "other_tool":
        call["name"] = "add_memory"
    elif case == "wrong_id":
        reply["tool_use_id"] = "b"
    elif case == "error":
        reply["is_error"] = True
    elif case in ("wrong_brief", "wrong_package"):
        block = reply["content"][0]
        data = json.loads(block["text"])
        brief = next(i for i in data["memories"] if i["source"] == "handoff")
        if case == "wrong_brief":
            brief["content"] = brief["identifier"]
        else:
            brief["provenance"]["handoff"]["package_id"] = "other"
        block["text"] = json.dumps(data)
    elif case == "budget":
        result["subtype"] = "error_max_budget_usd"
    elif case == "denied":
        result["permission_denials"] = [{}]
    elif case == "truncated":
        events.pop()
    elif case == "extra_result":
        events.append(result)
    else:
        result["result"] = json.dumps({**json.loads(result["result"]), case: "invented"})
    with pytest.raises(ValueError):
        runpy.run_path(str(CHECKER))["check_stream"](map(json.dumps, events), package)


def test_continuation_malformed_input_is_not_echoed():
    result = subprocess.run(
        [sys.executable, str(CHECKER), "-", str(GOLDEN)],
        input="not-json-private-canary",
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode != 0 and "Continuation check failed" in result.stderr
    assert "private-canary" not in result.stdout + result.stderr


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("uv"), reason="Bash/uv demo")
def test_continuation_local_only(tmp_path):
    pytest.importorskip("mcp")
    runner = SHOWCASE / "run_claude_continuation.sh"
    env = {"HOME": str(Path.home()), "PATH": os.environ["PATH"]}
    for flag in ("--invalid", "--live"):
        rejected = subprocess.run([runner, flag], env=env, capture_output=True, timeout=10)
        assert rejected.returncode == 2
    result = subprocess.run(
        [runner, "--local-only"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert "Read-only MCP: verified" in result.stdout
    assert "Claude was not invoked" in result.stdout
    assert SECRET_VALUE not in result.stdout + result.stderr
    work = Path(result.stdout.split("work dir: ", 1)[1].splitlines()[0])
    assert not work.exists()

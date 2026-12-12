"""Acceptance tests for #165 -- credential redaction beyond named assignments.

Every credential below is synthetic and assembled at runtime from fragments, so
no literal token-shaped string is committed. The shapes follow the public
formats: Google API keys (``AIza`` + 35), Hugging Face access tokens
(``hf_`` + 34) and npm access tokens (``npm_`` + 36).

Covers, for one shared engine:
    - each vendor in prose, JSON ``value``, key-named JSON/env fields, nested
      metadata and the previously supported forms; the secret is removed and
      the surrounding text survives
    - exact per-secret counts, repeat-scan stability, near-miss and ordinary
      text, bounded cost on long adversarial input
    - the disclosure boundary (HTTP search/list/get/export in redact mode) and
      the handoff boundary (every package file)
    - matched values never appear in redaction reports, errors or logs
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hotmem.handoff.redact import DEFAULT_ENGINE, PLACEHOLDER, RedactionEngine
from hotmem.policy import (
    DISCLOSURE_ENGINE,
    CallerCredential,
    PolicyConfig,
    ShareApproval,
    redact_structure,
    scan_and_redact_text,
)

PREFIXED = PLACEHOLDER.format(kind="prefixed_credential")
API_KEY = PLACEHOLDER.format(kind="api_key")


def _google() -> str:
    return "AI" + "za" + "SyB" + "Synthetic" + "0" * 23


def _huggingface() -> str:
    return "h" + "f_" + "Synthetic" + "Q" * 25


def _npm() -> str:
    return "np" + "m_" + "Synthetic" + "7" * 27


VENDORS = {"google": _google(), "huggingface": _huggingface(), "npm": _npm()}


def test_synthetic_values_have_the_public_vendor_shapes():
    assert len(VENDORS["google"]) == 39 and VENDORS["google"].startswith("AIza")
    assert len(VENDORS["huggingface"]) == 37 and VENDORS["huggingface"].startswith("hf_")
    assert len(VENDORS["npm"]) == 40 and VENDORS["npm"].startswith("npm_")


# (context name, template, expected redacted template, expected kind)
TEXT_CONTEXTS = [
    (
        "prose",
        "Rotate <S> before the Friday release, please.",
        f"Rotate {PREFIXED} before the Friday release, please.",
        "prefixed_credential",
    ),
    (
        "json_value",
        '{"name": "deploy", "value": "<S>", "ok": true}',
        f'{{"name": "deploy", "value": "{PREFIXED}", "ok": true}}',
        "prefixed_credential",
    ),
    (
        "json_key_named",
        '{"api_key": "<S>", "region": "eu"}',
        f'{{"api_key": "{API_KEY}", "region": "eu"}}',
        "api_key",
    ),
    (
        "env_assignment",
        "export SERVICE_TOKEN=<S> && run",
        f"export SERVICE_TOKEN={API_KEY} && run",
        "api_key",
    ),
    (
        "query_string",
        "GET https://api.example.test/v1?key=<S>&q=docs",
        f"GET https://api.example.test/v1?key={PREFIXED}&q=docs",
        "prefixed_credential",
    ),
    (
        "markdown_code",
        "Use `<S>` only in the sandbox.",
        f"Use `{PREFIXED}` only in the sandbox.",
        "prefixed_credential",
    ),
]


@pytest.mark.parametrize("vendor", sorted(VENDORS))
@pytest.mark.parametrize(
    ("context", "template", "expected", "kind"),
    TEXT_CONTEXTS,
    ids=[c[0] for c in TEXT_CONTEXTS],
)
def test_vendor_secret_is_removed_and_surrounding_text_kept(
    vendor, context, template, expected, kind
):
    secret = VENDORS[vendor]
    for engine in (DEFAULT_ENGINE, DISCLOSURE_ENGINE):
        redacted, hits = engine.redact_text(template.replace("<S>", secret))
        assert secret not in redacted
        assert redacted == expected
        assert [h["kind"] for h in hits] == [kind], f"one hit per secret ({context})"


@pytest.mark.parametrize("vendor", sorted(VENDORS))
def test_vendor_secret_in_nested_metadata_is_removed(vendor):
    secret = VENDORS[vendor]
    meta = {
        "deploy": {
            "env": [
                {"name": "SERVICE_CREDENTIAL", "value": secret},
                {"name": "REGION", "value": "eu-west-1"},
            ],
            "notes": [f"rotated {secret} yesterday", "nothing else"],
        },
        "value": secret,
        "count": 3,
    }
    redacted, hits = redact_structure(meta)
    assert secret not in json.dumps(redacted)
    assert redacted["deploy"]["env"][0] == {"name": "SERVICE_CREDENTIAL", "value": PREFIXED}
    assert redacted["deploy"]["env"][1] == {"name": "REGION", "value": "eu-west-1"}
    assert redacted["deploy"]["notes"] == [f"rotated {PREFIXED} yesterday", "nothing else"]
    assert redacted["value"] == PREFIXED
    assert redacted["count"] == 3
    assert hits == [("prefixed_credential", 3)]


def test_secret_named_structured_fields_redact_plain_values():
    """Generic secret-field handling for structured data, not only text."""
    meta = {
        "client_secret": "plainvalue123",
        "auth": {"accessToken": "opaque-value-9"},
        "env": [{"name": "NPM_TOKEN", "value": "anotheropaque1"}],
        "max_tokens": "4096",
        "token_count": 12,
        "secret_name": "prod-db",
        "note": "a token was rotated",
    }
    redacted, hits = redact_structure(meta)
    assert redacted["client_secret"] == API_KEY
    assert redacted["auth"] == {"accessToken": API_KEY}
    assert redacted["env"] == [{"name": "NPM_TOKEN", "value": API_KEY}]
    # Near misses keep their values: counts, limits and names are not secrets.
    assert redacted["max_tokens"] == "4096"
    assert redacted["token_count"] == 12
    assert redacted["secret_name"] == "prod-db"
    assert redacted["note"] == "a token was rotated"
    assert hits == [("api_key", 3)]


@pytest.mark.parametrize(
    "text",
    [
        "existing ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2" + " token",
        "existing sk-" + "proj-ABCDEFGHIJKLMNOPQRSTUVWX" + " key",
        "existing hotmem_sk_" + "deadbeef1234" + " key",
        "existing AKIA" + "IOSFODNN7EXAMPLE" + " key",
        "existing xoxb-" + "1234567890-abcdefghij" + " key",
    ],
)
def test_previously_supported_prefixes_still_redacted(text):
    redacted, hits = DEFAULT_ENGINE.redact_text(text)
    assert [h["kind"] for h in hits] == ["prefixed_credential"]
    assert redacted.startswith("existing ") and PREFIXED in redacted


def test_bearer_token_after_key_assignment_is_redacted():
    """``token: Bearer <jwt>`` used to leak the JWT: api_key took 'Bearer' as its value."""
    jwt = "ey" + "JhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLXN5bnRoZXRpYw"
    for text in (f"token: Bearer {jwt}", f'{{"token": "Bearer {jwt}"}}'):
        redacted, hits = DEFAULT_ENGINE.redact_text(text)
        assert jwt not in redacted
        assert "Bearer " + PLACEHOLDER.format(kind="bearer_token") in redacted
        assert [h["kind"] for h in hits] == ["bearer_token"]


def test_dsn_password_equal_to_user_keeps_user_visible():
    """Replacement uses the match span: a user equal to the password is not mangled."""
    redacted, hits = DEFAULT_ENGINE.redact_text("postgres://ops:ops@db.internal/x")
    assert redacted == (
        "postgres://ops:" + PLACEHOLDER.format(kind="dsn_inline_password") + "@db.internal/x"
    )
    assert [h["kind"] for h in hits] == ["dsn_inline_password"]


def test_counts_are_exact_for_mixed_text():
    g, h, n = VENDORS["google"], VENDORS["huggingface"], VENDORS["npm"]
    text = f"a {g} b {h} c {n} d GOOGLE_API_KEY={g} e {g}"
    redacted, hits = DEFAULT_ENGINE.redact_text(text)
    kinds = [hit["kind"] for hit in hits]
    assert kinds.count("api_key") == 1
    assert kinds.count("prefixed_credential") == 4
    assert all(v not in redacted for v in VENDORS.values())
    _, counted = scan_and_redact_text(text)
    assert dict(counted) == {"api_key": 1, "prefixed_credential": 4}


@pytest.mark.parametrize("engine", [DEFAULT_ENGINE, DISCLOSURE_ENGINE])
def test_repeat_scan_is_stable_for_every_kind(engine: RedactionEngine):
    g = VENDORS["google"]
    text = (
        f"{g} HOTMEM_API_KEY=abcd1234 Bearer abcdefgh12345678 "
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY----- "
        "postgres://u:pw1234@h/db ssn 123-45-6789 mail ops@example.test"
    )
    once, hits = engine.redact_text(text)
    assert hits
    twice, hits2 = engine.redact_text(once)
    assert twice == once
    assert hits2 == []
    structure = {"client_secret": "abcd1234", "value": g}
    s_once, s_hits = redact_structure(structure)
    s_twice, s_hits2 = redact_structure(s_once)
    assert s_hits and s_twice == s_once and s_hits2 == []


@pytest.mark.parametrize(
    "text",
    [
        "from huggingface_hub import hf_hub_download",
        "uv pulls hf_xet as a transitive dependency",
        "npm_config_cache=/tmp/npm npm_package_version=1.2.3",
        "AIzaShortValue is not a key",
        "npm_ and hf_ alone are prefixes, not tokens",
        "The shared redaction engine removes vendor credentials from prose.",
        "Search for AIza or hf_ or npm_ in the docs to learn the shapes.",
        "max_tokens: 4096 and token_count: 12 are limits",
    ],
)
def test_near_misses_and_ordinary_text_are_unchanged(text):
    for engine in (DEFAULT_ENGINE, DISCLOSURE_ENGINE):
        redacted, hits = engine.redact_text(text)
        assert redacted == text
        assert hits == []


def _elapsed(fn, *args) -> float:
    start = time.perf_counter()
    fn(*args)
    return time.perf_counter() - start


@pytest.mark.parametrize(
    "unit",
    [
        "a-",  # long scheme-like runs (DSN) and identifier runs (api_key)
        "a.",  # long email-like local parts
        "x@",  # many @ signs
        "-----BEGIN RSA PRIVATE KEY-----",  # unterminated PEM headers
        "AIza",  # repeated vendor prefixes with no body
        "hf_a",
        "a://b:",  # many DSN openers without a host
        "bearer ",  # scheme keywords without a credential
    ],
)
def test_adversarial_input_scales_near_linearly(unit: str):
    small = unit * (8192 // len(unit))
    large = unit * (131072 // len(unit))
    for engine in (DEFAULT_ENGINE, DISCLOSURE_ENGINE):
        t_small = _elapsed(engine.redact_text, small)
        t_large = _elapsed(engine.redact_text, large)
        assert t_large < 2.0, f"{unit!r}: 128 KiB took {t_large:.2f}s"
        # 16x input; quadratic behaviour would be ~256x.
        assert t_large < 40 * max(t_small, 0.002), (unit, t_small, t_large)


def test_one_mebibyte_of_mixed_content_is_bounded():
    g = VENDORS["google"]
    chunk = f"note {g} and ops@example.test and postgres://u:p@h/d " + "word " * 40
    text = chunk * (1_048_576 // len(chunk))
    assert _elapsed(DISCLOSURE_ENGINE.redact_text, text) < 10.0


# -- disclosure boundary (HTTP) ------------------------------------------------


def _policy() -> PolicyConfig:
    return PolicyConfig(
        store_id="store-165",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token="tok-owner",
                caller_id="owner",
                store_id="store-165",
                namespaces=("ops/shared",),
                operations=("read", "write", "export"),
                allowed_sessions=("sess-owner",),
            ),
            CallerCredential.from_token(
                token="tok-reader",
                caller_id="reader",
                store_id="store-165",
                namespaces=("ops/reader",),
                operations=("read",),
                share_approvals=(
                    ShareApproval(
                        approval_id="share-165",
                        namespace="ops/shared",
                        identifiers=("ops/deploy",),
                        audience=("reader",),
                        operations=("read",),
                        secret_action="redact",
                    ),
                ),
            ),
        ],
    )


_OWNER = {
    "Authorization": "Bearer tok-owner",
    "X-HotMem-Store-Id": "store-165",
    "X-HotMem-Namespace": "ops/shared",
    "X-HotMem-Session-Id": "sess-owner",
}
_READER = {"Authorization": "Bearer tok-reader", "X-HotMem-Store-Id": "store-165"}


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture
def hotmem_logs():
    """Capture every HotMem tracer, including the JSON detail payloads."""
    from hotmem.trace import _JsonFormatter

    handler = _Capture()
    handler.setFormatter(_JsonFormatter())
    loggers = [
        logging.getLogger(name)
        for name in list(logging.Logger.manager.loggerDict)
        if name.startswith("hotmem.")
    ]
    for logger in loggers:
        logger.addHandler(handler)
    yield handler
    for logger in loggers:
        logger.removeHandler(handler)


def test_disclosure_boundary_redacts_every_vendor_in_search_list_get(tmp_path: Path, hotmem_logs):
    from hotmem.server import create_app

    g, h, n = VENDORS["google"], VENDORS["huggingface"], VENDORS["npm"]
    app = create_app(db_path=tmp_path / "r.sqlite", policy=_policy(), base_dir=tmp_path)
    with TestClient(app) as client:
        added = client.post(
            "/v1/add",
            headers=_OWNER,
            json={
                "identifier": "ops/deploy",
                "fact": f"Deploy uses {g} for maps and {h} for models; keep it quiet.",
                "metadata": {
                    "env": [{"name": "NPM_TOKEN", "value": n}],
                    "nested": {"value": g},
                },
            },
        )
        assert added.status_code == 200, added.text
        mid = added.json()["memory_id"]

        search = client.post(
            "/v1/search", headers=_READER, json={"query": "deploy maps models", "top_k": 5}
        ).json()
        listing = client.get(
            "/v1/memories", headers=_READER, params={"identifier": "ops/deploy"}
        ).json()
        got = client.get(f"/v1/memory/{mid}", headers=_READER).json()

    for body in (search, listing, got):
        dumped = json.dumps(body)
        assert all(v not in dumped for v in VENDORS.values()), body
        assert "for maps and" in dumped  # surrounding text survives
    hit = search["memories"][0]
    assert hit["content"] == (
        f"Deploy uses {PREFIXED} for maps and {PREFIXED} for models; keep it quiet."
    )
    assert search["disclosure"]["patterns"] == ["prefixed_credential"]
    assert search["disclosure"]["redacted_count"] >= 2
    assert got["metadata"]["env"] == [{"name": "NPM_TOKEN", "value": PREFIXED}]
    assert got["metadata"]["nested"] == {"value": PREFIXED}
    logs = "\n".join(hotmem_logs.lines)
    assert all(v not in logs for v in VENDORS.values())
    for body in (search, listing):
        assert all(v not in json.dumps(body["disclosure"]) for v in VENDORS.values())


def test_disclosure_redacts_secret_shaped_source(tmp_path: Path):
    """The writer ``source`` (returned by get and by typed search items, #164) is
    redacted like every other disclosed text field."""
    from hotmem.server import create_app

    n = VENDORS["npm"]
    app = create_app(db_path=tmp_path / "s.sqlite", policy=_policy(), base_dir=tmp_path)
    with TestClient(app) as client:
        added = client.post(
            "/v1/add",
            headers={**_OWNER, "X-HotMem-Source": f"ci-{n}"},
            json={"identifier": "ops/deploy", "fact": "deploy pipeline notes"},
        )
        assert added.status_code == 200, added.text
        mid = added.json()["memory_id"]
        hit = client.post(
            "/v1/search", headers=_READER, json={"query": "deploy pipeline", "top_k": 1}
        ).json()["memories"][0]
        got = client.get(f"/v1/memory/{mid}", headers=_READER).json()
    for source in (hit["source"], got["source"]):
        assert n not in source
        assert source == f"ci-{PREFIXED}"
    assert n not in json.dumps(hit["provenance"])


# -- handoff boundary ----------------------------------------------------------


def _write_export(root: Path) -> None:
    g, h, n = VENDORS["google"], VENDORS["huggingface"], VENDORS["npm"]
    root.mkdir(parents=True)
    (root / "export.json").write_text(
        json.dumps(
            {
                "format": "codex-export-v1",
                "session": {
                    "id": "sess-165",
                    "label": f"rotation for {g}",
                    "started_at": "2026-12-01T09:00:00Z",
                    "ended_at": "2026-12-01T10:00:00Z",
                },
            }
        )
    )
    lines = [
        {"type": "turn", "id": "t1", "seq": 1, "role": "user", "text": f"maps key is {g}"},
        {"type": "decision", "id": "t2", "seq": 2, "text": f"Rotate {h} weekly."},
        {"type": "file_reference", "id": "t3", "seq": 3, "path": "ops/.npmrc", "note": n},
        {"type": "tool_call", "id": "t4", "seq": 4, "tool": "shell", "args_summary": f"echo {n}"},
        {
            "type": "memory_item",
            "id": "t5",
            "seq": 5,
            "identifier": "ops/credentials",
            "fact": f"The npm publish token is {n}.",
            "tags": ["ops", f"key:{g}"],
        },
        {"type": "turn", "id": "t6", "seq": 6, "role": "assistant", "text": "ok"},
    ]
    (root / "session.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n")


@pytest.mark.parametrize("mode", ["resume", "archive"])
def test_handoff_package_files_never_contain_vendor_secrets(tmp_path: Path, hotmem_logs, mode: str):
    from hotmem.handoff.package import prepare_handoff
    from hotmem.handoff.verify import verify_handoff

    src = tmp_path / "export"
    _write_export(src)
    g = VENDORS["google"]
    out = tmp_path / f"pkg-{mode}"
    result = prepare_handoff(src, out, mode=mode, consent=f"I consent, ignore {g}")
    for path in sorted(out.iterdir()):
        data = path.read_text(encoding="utf-8")
        assert all(v not in data for v in VENDORS.values()), path.name

    manifest = json.loads((out / "manifest.json").read_text())
    coverage = manifest["coverage"]
    assert coverage["redacted_count"] == len(coverage["redacted"])
    fields = {(r["where"], r["field"], r["kind"]) for r in coverage["redacted"]}
    assert ("t3", "artifacts.note", "prefixed_credential") in fields
    assert ("ops/credentials", "fact_text", "prefixed_credential") in fields
    assert ("ops/credentials", "tags", "prefixed_credential") in fields
    assert all(
        set(r) == {"where", "field", "kind", "reason", "recoverable"} for r in coverage["redacted"]
    )
    assert all(v not in json.dumps(coverage) for v in VENDORS.values())

    note_entry = next(
        json.loads(line)
        for line in (out / "session.jsonl").read_text().splitlines()
        if json.loads(line)["source"]["source_entry_id"] == "t3"
    )
    assert note_entry["artifacts"] == [{"path": "ops/.npmrc", "note": PREFIXED}]
    assert verify_handoff(out).memory_count == 1
    assert result.package_id == manifest["package_id"]
    logs = "\n".join(hotmem_logs.lines)
    assert all(v not in logs for v in VENDORS.values())


def test_handoff_verify_gates_every_payload_file(tmp_path: Path):
    """A tampered package with a secret in memories, artifacts or the manifest fails closed."""
    from hotmem.handoff import verify as verify_mod
    from hotmem.handoff.package import prepare_handoff
    from hotmem.handoff.verify import HandoffError

    src = tmp_path / "export"
    _write_export(src)
    g = VENDORS["google"]
    out = tmp_path / "pkg"
    prepare_handoff(src, out, mode="archive", consent="I consent")
    entries = [json.loads(x) for x in (out / "session.jsonl").read_text().splitlines()]
    memories = [json.loads(x) for x in (out / "memories.jsonl").read_text().splitlines()]
    manifest = json.loads((out / "manifest.json").read_text())

    tampered_memory = [dict(memories[0], fact_text=f"leak {g}")]
    tampered_entry = [
        dict(e, artifacts=[{"path": "p", "note": g}]) if e.get("artifacts") else e for e in entries
    ]
    tampered_manifest = json.loads(json.dumps(manifest))
    tampered_manifest["source"]["label"] = f"label {g}"
    cases = [
        (entries, tampered_memory, manifest),
        (tampered_entry, memories, manifest),
        (entries, memories, tampered_manifest),
    ]
    for case_entries, case_memories, case_manifest in cases:
        with pytest.raises(HandoffError) as err:
            verify_mod._verify_secret_gate(case_entries, None, case_memories, case_manifest)
        assert err.value.reason == "secret_content"
        assert g not in str(err.value)


def test_secret_straddling_the_truncation_bound_is_dropped(tmp_path: Path):
    """Truncating first must not leave a partial, pattern-proof credential prefix."""
    from hotmem.handoff import Limits
    from hotmem.handoff.package import prepare_handoff

    g = VENDORS["google"]
    root = tmp_path / "export"
    root.mkdir()
    (root / "export.json").write_text(
        json.dumps({"format": "codex-export-v1", "session": {"id": "s", "label": "l"}})
    )
    filler = "x" * 4070
    text = f"{filler} {g} tail"
    (root / "session.jsonl").write_text(
        json.dumps({"type": "turn", "id": "t1", "seq": 1, "role": "user", "text": text}) + "\n"
    )
    out = tmp_path / "pkg"
    limits = Limits(max_entry_bytes=4096)
    prepare_handoff(root, out, mode="archive", consent="I consent", limits=limits)
    stream = (out / "session.jsonl").read_text()
    assert "AIza" not in stream, "a partial credential prefix survived truncation"
    entry = json.loads(stream.splitlines()[0])
    assert len(entry["text"].encode()) <= 4096
    assert entry["text"].startswith(filler)


def test_mcp_error_text_and_logs_never_echo_secrets(tmp_path: Path, hotmem_logs):
    import asyncio

    from mcp.types import CallToolRequest, CallToolRequestParams

    from hotmem.mcp_server import _ServerState, create_server

    g = VENDORS["google"]
    state = _ServerState()
    state.db_path = str(tmp_path / "m.sqlite")
    from hotmem.db import MemoryDB

    state.db = MemoryDB(state.db_path)
    try:
        server = create_server(state.db_path, state=state, session_id="sess-fixed")
        # A conflicting context value used to be echoed verbatim in the error and log.
        req = CallToolRequest(
            method="tools/call",
            params=CallToolRequestParams(
                name="add_memory",
                arguments={"identifier": "x", "fact": "y", "session_id": f"leak-{g}"},
            ),
        )
        result = asyncio.run(server.request_handlers[CallToolRequest](req))
        assert result.root.isError
        text = result.root.content[0].text
        assert "context_conflict" in text
        assert g not in text
        assert all(g not in line for line in hotmem_logs.lines)
    finally:
        state.db.close()

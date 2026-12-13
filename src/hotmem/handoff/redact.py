"""Deny-by-default redaction for handoff content (#101) and disclosure (#110, #165).

Purpose:
    The ONE shared credential redaction engine. Layer 2 and layer 3 of the
    handoff-v1 §7 redaction policy: secret patterns over all transferred
    text (credentials, tokens, private keys) replaced with
    ``[REDACTED:<kind>]`` placeholders, plus an output gate that re-scans
    rendered briefs and error strings so redacted values can never leak
    through logs or diagnostics (acceptance criterion 5). The daemon
    disclosure engine (``hotmem.policy.DISCLOSURE_ENGINE``) is this pattern
    set plus PII patterns; it never keeps a separate copy of these shapes.

    Records carry the secret KIND and location only — never the value.
    Patterns cannot recognise every arbitrary secret; they cover the
    documented credential shapes and secret-named fields.

Interface:
    RedactionEngine.patterns — the compiled deny-by-default pattern set
    engine.redact_text(text) -> (redacted_text, hits)   # hits: [{kind, reason}]
    engine.scan(text) -> [kind, ...]                    # detect without replacing
    engine.secret_spans(text) -> [(start, end), ...]    # match spans, for safe cuts
    engine.redact_structure(value) -> (value, hits)     # nested dicts/lists
    scrub(text) -> str                                  # redact for logs/errors
    assert_no_secrets(text) — the output gate (raises RedactionLeakError)
    redact_normalized(session) -> NormalizedSession     # entries + memories

Deps: stdlib + hotmem.handoff.session (NormalizedSession) + hotmem.handoff.report
    + hotmem.interchange.canonical (content hashes).
Extension: new credential shapes extend the pattern set; kinds are
    machine-stable contract values, so new vendor shapes join the existing
    ``prefixed_credential`` kind.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from hotmem.handoff.report import redaction
from hotmem.handoff.session import NormalizedSession
from hotmem.interchange.canonical import compute_content_hash
from hotmem.trace import get_tracer

_trace = get_tracer("handoff.redact")

PLACEHOLDER = "[REDACTED:{kind}]"
_PLACEHOLDER_RE = re.compile(r"\[REDACTED:[a-z_]+\]")

# The secret-name keywords shared by text assignments and structured fields.
# ``tokens`` (plural) names counters such as max_tokens, never a credential.
_SECRET_KEYWORDS = r"(?:api[_-]?key|apikey|secret|token(?!s(?![a-z0-9]))|password|passwd|pwd)"

# Kind, pattern, reason. Order matters: assignment patterns run before
# prefixed-credential patterns so the surrounding context survives.
#
# Bounded cost (#165): every pattern either starts at a run boundary
# (lookbehind) or at a literal, and every repetition that could rescan a
# long run is bounded, so adversarial input (long ``a-a-a`` / ``a.a.a``
# runs, many unterminated PEM headers or DSN openers) stays near-linear.
_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "api_key",
        # <name>=value / <name>: value for api keys, secrets, tokens,
        # passwords — including env-var style names (HOTMEM_API_KEY,
        # GITHUB_TOKEN) where the keyword is a suffix of a longer
        # identifier, and JSON/config forms where the name is quoted
        # ("api_key": "value").
        #
        # Performance: the leading ``(?<![a-z0-9_.-])`` anchors every
        # attempt at an identifier-run boundary. Without it the engine
        # retries the whole prefix/keyword combination at every character,
        # which cost ~113 s for a single 64 KiB entry (the configured
        # max_entry_bytes) and made prepare/verify hang on legitimate
        # single-token content (base64 blobs, minified JSON, long tokens).
        # Recall is unaffected: any maximal identifier run that contains a
        # keyword also *starts* at a boundary, so the run start is always a
        # candidate position. The bounded ``{0,64}`` prefix follows
        # env-var identifiers, which are far shorter than 64 chars.
        #
        # Brackets are excluded from the value charset so the engine's own
        # [REDACTED:<kind>] placeholder can never re-match (gate stability).
        # A value that is itself an HTTP auth scheme (``token: Bearer <jwt>``)
        # is left to the bearer_token pattern, which redacts the credential.
        re.compile(
            r"(?i)(?<![a-z0-9_.-])([a-z0-9_.-]{0,64}" + _SECRET_KEYWORDS + r"[a-z0-9_.-]{0,64})"
            r"[\"']?\s{0,16}[=:]\s{0,16}[\"']?(?!(?:bearer|basic)\s)([^\s\"'\[\]]{4,})[\"']?"
        ),
        "credential pattern: key/password assignment",
    ),
    (
        "bearer_token",
        # The scheme keyword stays visible; the credential itself is group 2.
        re.compile(r"(?i)\b(bearer[ \t]{1,16})([A-Za-z0-9\-._~+/=]{8,})"),
        "credential pattern: bearer token",
    ),
    (
        "private_key",
        # The body may not cross another BEGIN header, so a run of
        # unterminated headers is scanned once instead of once per header.
        re.compile(
            r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----"
            r"(?:(?!-----BEGIN )(?s:.))*?"
            r"-----END [A-Z ]{0,40}PRIVATE KEY-----"
        ),
        "credential pattern: PEM private key block",
    ),
    (
        "prefixed_credential",
        # Vendor shapes: GitHub (ghp_, github_pat_), OpenAI (sk-), HotMem
        # (hotmem_sk_), Slack (xox?-), AWS (AKIA), Google API keys
        # (AIza + 35), Hugging Face (hf_ + 34) and npm (npm_ + 36) (#165).
        # Lookarounds instead of \b so a trailing - or _ in the body is
        # redacted too and a fixed-length key glued to more token
        # characters is not mistaken for one.
        re.compile(
            r"(?<![A-Za-z0-9_])(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"sk-[A-Za-z0-9_-]{16,}|hotmem_sk_[A-Za-z0-9]{8,}|"
            r"xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
            r"AIza[0-9A-Za-z_-]{35}|hf_[A-Za-z0-9]{30,}|npm_[A-Za-z0-9]{36,})"
            r"(?![A-Za-z0-9_-])"
        ),
        "credential pattern: vendor-prefixed credential",
    ),
    (
        "dsn_inline_password",
        # Keep scheme/user visible; replace only the inline password.
        re.compile(
            r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{0,31}://[^/\s:@]{1,256}:)"
            r"([^@\s\"\'\[\]]{1,256})(?=@[^\s\"\']+)"
        ),
        "credential pattern: inline DSN password",
    ),
)

# Structured fields (#165): a dict key naming a secret redacts its string
# value, and ``{"name"|"key": <secret name>, "value": ...}`` pairs (env
# lists, k8s/CI variables) redact ``value``. Counters, limits, ids and names
# that merely mention a keyword are not secrets.
_SECRET_FIELD_RE = re.compile(r"(?i)" + _SECRET_KEYWORDS + r"|credential|private[_-]?key")
_NON_SECRET_FIELD_RE = re.compile(
    r"(?i)(?:[_.-]?(?:count|counts|limit|budget|usage|used|type|id|ids|kind|name|names|"
    r"url|uri|path|file|ref|hint|length|len|expiry|expires|expires_at|ttl|version))$"
)
_PAIR_NAME_KEYS = ("name", "key")


def _is_secret_field(name: str) -> bool:
    return bool(_SECRET_FIELD_RE.search(name)) and not _NON_SECRET_FIELD_RE.search(name)


def _make_replacer(kind: str):
    """Build the per-pattern replacement function (binds kind by closure)."""

    def _replace(match: re.Match[str]) -> str:
        groups = match.groups()
        # Patterns that capture a visible prefix keep it: only the value
        # (last group) is replaced, by span, so equal text elsewhere in the
        # match (a DSN user equal to its password) is not touched.
        if groups and groups[-1] is not None and len(groups) >= 2:
            whole = match.group(0)
            start = match.start(len(groups)) - match.start()
            end = match.end(len(groups)) - match.start()
            return whole[:start] + PLACEHOLDER.format(kind=kind) + whole[end:]
        return PLACEHOLDER.format(kind=kind)

    return _replace


@dataclass(frozen=True)
class RedactionEngine:
    """The deny-by-default pattern set (handoff-v1 §7 layer 2)."""

    patterns: tuple[tuple[str, re.Pattern[str], str], ...] = _PATTERNS

    def redact_text(self, text: str) -> tuple[str, list[dict[str, str]]]:
        """Replace every secret in ``text``; return hits with kind + reason.

        Hits never carry the matched value — only the kind and the static
        reason, so records and logs stay leak-free by construction.
        """
        hits: list[dict[str, str]] = []
        for kind, pattern, reason in self.patterns:
            text, count = pattern.subn(_make_replacer(kind), text)
            hits.extend({"kind": kind, "reason": reason} for _ in range(count))
        return text, hits

    def scan(self, text: str) -> list[str]:
        """Detect secret kinds without replacing (the output gate's probe)."""
        kinds: list[str] = []
        for kind, pattern, _reason in self.patterns:
            if pattern.search(text):
                kinds.append(kind)
        return kinds

    def secret_spans(self, text: str) -> list[tuple[int, int]]:
        """Character spans of every match, so callers can cut text safely."""
        return [
            m.span() for _kind, pattern, _reason in self.patterns for m in pattern.finditer(text)
        ]

    def redact_structure(self, value: Any) -> tuple[Any, list[dict[str, str]]]:
        """Redact JSON-like values: strings, nested lists and dicts.

        Fields whose keys contain a recognized credential are dropped to avoid
        key collisions. A secret-named key redacts its whole
        string value; a ``name``/``key`` + ``value`` pair naming a secret
        redacts ``value``. Values already equal to a placeholder are left
        alone so repeated scans are stable.
        """
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            out_list: list[Any] = []
            hits: list[dict[str, str]] = []
            for item in value:
                red, item_hits = self.redact_structure(item)
                out_list.append(red)
                hits.extend(item_hits)
            return out_list, hits
        if isinstance(value, dict):
            pair_secret = any(
                isinstance(value.get(k), str) and _is_secret_field(value[k])
                for k in _PAIR_NAME_KEYS
            )
            out_dict: dict[str, Any] = {}
            hits = []
            for k, v in value.items():
                if isinstance(k, str):
                    _, key_hits = self.redact_text(k)
                    if key_hits:
                        hits.extend(key_hits)
                        continue
                secret_named = isinstance(k, str) and (
                    _is_secret_field(k) or (pair_secret and k == "value")
                )
                if secret_named and isinstance(v, str) and len(v) >= 4:
                    red_text, text_hits = self.redact_text(v)
                    if text_hits:
                        out_dict[k] = red_text
                        hits.extend(text_hits)
                    elif _PLACEHOLDER_RE.fullmatch(v):
                        out_dict[k] = v
                    else:
                        out_dict[k] = PLACEHOLDER.format(kind="api_key")
                        hits.append({"kind": "api_key", "reason": _SECRET_FIELD_REASON})
                    continue
                red, v_hits = self.redact_structure(v)
                out_dict[k] = red
                hits.extend(v_hits)
            return out_dict, hits
        return value, []


_SECRET_FIELD_REASON = "credential pattern: secret-named field"

DEFAULT_ENGINE = RedactionEngine()


def scrub(text: str) -> str:
    """Redact credential shapes from a log or error string (never raises)."""
    if not text:
        return text
    return DEFAULT_ENGINE.redact_text(text)[0]


class RedactionLeakError(ValueError):
    """Raised by the output gate when a secret kind appears in output.

    The message names the KIND and location context only — never the value.
    A ValueError subclass so every surface's existing invalid-input handler
    reports it as an actionable, value-free error.
    """

    def __init__(self, kinds: list[str], where: str) -> None:
        self.kinds = kinds
        self.where = where
        super().__init__(
            f"redaction gate failed: secret kind(s) {', '.join(sorted(set(kinds)))} "
            f"still present in {where}"
        )


def assert_no_secrets(text: str, *, where: str = "output") -> None:
    """The layer-3 output gate (handoff-v1 §7): fail closed on any secret kind.

    Raise RedactionLeakError naming the kind and location; the message never
    includes the matched value.
    """
    kinds = DEFAULT_ENGINE.scan(text)
    if kinds:
        raise RedactionLeakError(kinds, where)


def assert_no_handoff_secrets(value: Any, *, where: str) -> None:
    """Gate package structures, including keys, without naming untrusted fields."""
    if isinstance(value, str):
        assert_no_secrets(value, where=where)
    elif isinstance(value, (list, tuple)):
        for item in value:
            assert_no_handoff_secrets(item, where=where)
    elif isinstance(value, dict):
        pair_secret = any(
            isinstance(value.get(key), str) and _is_secret_field(value[key])
            for key in _PAIR_NAME_KEYS
        )
        for key, item in value.items():
            if isinstance(key, str):
                assert_no_secrets(key, where=where)
                if (
                    (_is_secret_field(key) or (pair_secret and key == "value"))
                    and isinstance(item, str)
                    and item
                    and not _PLACEHOLDER_RE.fullmatch(item)
                ):
                    raise RedactionLeakError(["api_key"], where)
            assert_no_handoff_secrets(item, where=where)


def clip_redacted_text(text: str, max_chars: int) -> str:
    """Clip sanitized text without emitting a partial redaction marker."""
    cut = max(0, max_chars)
    if len(text) <= cut:
        return text
    for marker in _PLACEHOLDER_RE.finditer(text):
        if marker.start() < cut < marker.end():
            return text[: marker.start()]
    return text[:cut]


def redact_normalized(
    session: NormalizedSession, engine: RedactionEngine | None = None
) -> NormalizedSession:
    """Apply layer-2 redaction to everything a package carries.

    Covers entry text, summaries and artifact notes/paths, memory
    identifiers, facts and tags, and the session label (#165). Returns a NEW
    NormalizedSession (frozen dataclass, replace): redacted text,
    ``redacted: true`` markers on touched entries, and redaction records in
    ``session.redactions`` with location and kind only. A memory whose
    identifier or fact changed gets a content hash over the redacted values,
    matching what hydration computes.
    """
    engine = engine or DEFAULT_ENGINE
    records: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []

    def _record(where: str, field_name: str, hits: list[dict[str, str]]) -> None:
        for hit in hits:
            records.append(
                redaction(where, field_name, hit["kind"], hit["reason"], recoverable=True)
            )

    label, label_hits = engine.redact_text(session.label or "")
    _record("session", "label", label_hits)

    for entry in session.entries:
        entry = dict(entry)
        where = entry["source"]["source_entry_id"]
        for field_name in ("text", "summary"):
            value = entry.get(field_name)
            if not isinstance(value, str) or not value:
                continue
            redacted, hits = engine.redact_text(value)
            if hits:
                entry[field_name] = redacted
                entry["redacted"] = True
                _record(where, field_name, hits)
        artifacts = entry.get("artifacts")
        if isinstance(artifacts, list):
            red_artifacts: list[Any] = []
            for artifact in artifacts:
                if not isinstance(artifact, dict):
                    red_artifacts.append(artifact)
                    continue
                artifact = dict(artifact)
                for field_name in ("path", "note"):
                    value = artifact.get(field_name)
                    if isinstance(value, str) and value:
                        redacted, hits = engine.redact_text(value)
                        if hits:
                            artifact[field_name] = redacted
                            entry["redacted"] = True
                            _record(where, f"artifacts.{field_name}", hits)
                red_artifacts.append(artifact)
            entry["artifacts"] = red_artifacts
        entries.append(entry)

    memory_records: list[dict[str, Any]] = []
    for record in session.memory_records:
        record = dict(record)
        identifier, id_hits = engine.redact_text(str(record.get("identifier") or ""))
        fact, fact_hits = engine.redact_text(str(record.get("fact_text") or ""))
        _record(identifier, "identifier", id_hits)
        _record(identifier, "fact_text", fact_hits)
        if isinstance(record.get("tags"), list):
            tags, tag_hits = engine.redact_structure(record["tags"])
            if tag_hits:
                record["tags"] = tags
                _record(identifier, "tags", tag_hits)
        if id_hits or fact_hits:
            record["identifier"] = identifier
            record["fact_text"] = fact
            record["content_hash"] = compute_content_hash(identifier, fact)
        memory_records.append(record)

    result = replace(
        session,
        label=label if label_hits else session.label,
        entries=entries,
        memory_records=memory_records,
        redactions=records,
    )
    if records:
        _trace.info(
            "redact",
            f"applied {len(records)} redaction record(s) across "
            f"{len(entries)} entries and {len(memory_records)} memories",
            detail={"session_id": session.session_id},
        )
    return result

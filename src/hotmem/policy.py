"""HotMem daemon policy & session attribution boundary (#109, #110, #111).

Purpose:
    Enforce credential-bound store/namespace/operation scope (#110) and
    explicit session/source attribution (#111) at the shared daemon operation
    boundary before candidate selection, sensitive processing, or mutation.

    - A supplied actor string, localhost binding, or origin header is never
      treated as authentication.
    - Management authority (`is_management=True`) is distinct from ordinary
      memory read/write access; a management-only credential cannot read raw
      private memories unless explicitly granted that namespace.
    - Policy filters candidates prior to ranking/output and redacts private
      payloads from activity streams and diagnostics.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hotmem.handoff.redact import DEFAULT_ENGINE as HANDOFF_ENGINE
from hotmem.handoff.redact import RedactionEngine

SESSION_ENVELOPE_VERSION = "hotmem-session-v1"
SUPPORTED_SESSION_ENVELOPE_VERSIONS: frozenset[str] = frozenset({SESSION_ENVELOPE_VERSION})
_MAX_CONTEXT_FIELD_LEN = 256
_MAX_TAGS_COUNT = 128
_MAX_TAG_LEN = 256

VALID_SECRET_ACTIONS: frozenset[str] = frozenset({"allow", "redact", "omit", "fail_closed"})
VALID_CLASSIFICATION_ACTIONS: frozenset[str] = frozenset({"allow", "omit", "fail_closed"})
PRIVATE_CLASSIFICATIONS: frozenset[str] = frozenset(
    {"private", "secret", "confidential", "restricted"}
)

# Private session modes (#160), sent as X-HotMem-Session-Mode. A mode only
# ever restricts a caller; it never grants access the policy does not.
SESSION_MODES: tuple[str, ...] = ("read-only", "amnesia")
SESSION_MODE_HEADER = "X-HotMem-Session-Mode"


def validate_session_mode(value: str | None) -> str | None:
    """Return the mode, ``None`` for no mode, or raise ``invalid_session_mode``."""
    if value is None or value == "":
        return None
    if value not in SESSION_MODES:
        raise PolicyError(
            400,
            "invalid_session_mode",
            f"session mode must be one of {', '.join(SESSION_MODES)}",
        )
    return value


_PII_DISCLOSURE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "pii_ssn",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        "pii pattern: US SSN",
    ),
    (
        "pii_email",
        # Starts only at a local-part run boundary and bounds both parts, so
        # long ``a.a.a`` runs and many ``@`` signs stay near-linear (#165).
        re.compile(
            r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@"
            r"[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}(?![A-Za-z0-9-])"
        ),
        "pii pattern: email address",
    ),
)
# One shared engine (#165): every credential shape comes from the handoff
# pattern set; the daemon disclosure boundary only adds PII patterns.
DISCLOSURE_ENGINE = RedactionEngine(patterns=(*HANDOFF_ENGINE.patterns, *_PII_DISCLOSURE_PATTERNS))


def _count_kinds(hits: list[dict[str, str]]) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for h in hits:
        counts[h["kind"]] = counts.get(h["kind"], 0) + 1
    return list(counts.items())


def scan_and_redact_text(text: str) -> tuple[str, list[tuple[str, int]]]:
    """Scan ``text`` for secret/PII patterns and replace matches with markers.

    Returns ``(redacted_text, [(pattern_name, count), ...])`` in deterministic
    pattern order without ever recording the raw matched substring.
    """
    if not text:
        return text, []
    redacted, raw_hits = DISCLOSURE_ENGINE.redact_text(text)
    if not raw_hits:
        return text, []
    return redacted, _count_kinds(raw_hits)


def detect_disclosure_patterns(text: str) -> list[str]:
    """Return sorted unique pattern names matched in ``text`` (never raw values)."""
    if not text:
        return []
    return sorted(set(DISCLOSURE_ENGINE.scan(text)))


@dataclass
class DisclosureReport:
    """Machine-readable summary of outbound redactions and policy omissions (#110)."""

    redacted_count: int = 0
    redacted_records: int = 0
    omitted_count: int = 0
    _reasons: set[str] = field(default_factory=set, repr=False)
    _patterns: set[str] = field(default_factory=set, repr=False)

    def record_redaction(
        self,
        *,
        memory_id: str,
        field_name: str,
        pattern: str,
        count: int,
    ) -> None:
        del memory_id, field_name  # aggregates only; identifiers stay unexposed
        self.redacted_count += count
        self._patterns.add(pattern)

    def record_omission(
        self,
        *,
        memory_id: str,
        identifier: str,
        reason: str,
        patterns: list[str] | None = None,
    ) -> None:
        del memory_id, identifier  # aggregates only; identifiers stay unexposed
        self.omitted_count += 1
        self._reasons.add(reason)
        if patterns:
            self._patterns.update(patterns)

    def to_dict(self) -> dict[str, Any]:
        return {
            "redacted_count": self.redacted_count,
            "redacted_records": self.redacted_records,
            "omitted_count": self.omitted_count,
            "reasons": sorted(self._reasons),
            "patterns": sorted(self._patterns),
        }


def hash_token(token: str) -> str:
    """Return SHA-256 hex digest of a bearer/client token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class PolicyError(Exception):
    """Structured policy/authentication/scope error raised at the daemon boundary."""

    def __init__(
        self,
        status_code: int,
        error: str,
        message: str,
        *,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": self.error,
            "message": self.message,
        }
        payload.update(self.detail)
        return payload


def _validate_secret_action(action: str) -> str:
    if action not in VALID_SECRET_ACTIONS:
        raise ValueError(
            f"invalid secret_action {action!r}; expected one of {sorted(VALID_SECRET_ACTIONS)}"
        )
    return action


def _validate_classification_action(action: str) -> str:
    if action not in VALID_CLASSIFICATION_ACTIONS:
        raise ValueError(
            f"invalid private_classification_action {action!r}; "
            f"expected one of {sorted(VALID_CLASSIFICATION_ACTIONS)}"
        )
    return action


def _redact_metadata_obj(value: Any) -> tuple[Any, list[tuple[str, int]]]:
    """Recursively redact a metadata object with the shared engine (#165).

    Strings are scanned; secret-named keys and ``name``/``value`` pairs
    naming a secret redact their values.
    """
    redacted, hits = DISCLOSURE_ENGINE.redact_structure(value)
    if not hits:
        return value, []
    return redacted, _count_kinds(hits)


def redact_structure(value: Any) -> tuple[Any, list[tuple[str, int]]]:
    """Recursively redact secret/PII patterns in arbitrary JSON-like values."""
    return _redact_metadata_obj(value)


def _is_private_classified(meta: dict[str, Any], tags: list[Any]) -> bool:
    cls_val = str(meta.get("classification") or "").strip().lower()
    vis_val = str(meta.get("visibility") or "").strip().lower()
    if cls_val in PRIVATE_CLASSIFICATIONS or vis_val in PRIVATE_CLASSIFICATIONS:
        return True
    if meta.get("private") is True:
        return True
    for tag in tags:
        t = str(tag).strip().lower()
        if t in PRIVATE_CLASSIFICATIONS:
            return True
        if ":" in t:
            t_key, _, t_val = t.partition(":")
            if (
                t_key.strip() in {"classification", "visibility", "sensitivity", "access", "scope"}
                and t_val.strip() in PRIVATE_CLASSIFICATIONS
            ):
                return True
    return False


def validate_context_field(
    name: str,
    value: Any,
    *,
    allow_empty: bool = True,
) -> str:
    """Validate an explicit session/harness/source context field (#111)."""
    if value is None:
        if not allow_empty:
            raise PolicyError(
                400,
                "invalid_session_context",
                f"{name} must be a non-empty string when supplied",
            )
        return ""
    if not isinstance(value, str):
        raise PolicyError(
            400,
            "invalid_session_context",
            f"{name} must be a string",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PolicyError(
            400,
            "invalid_session_context",
            f"{name} must not contain control characters",
        )
    stripped = value.strip()
    if len(stripped) > _MAX_CONTEXT_FIELD_LEN:
        raise PolicyError(
            400,
            "invalid_session_context",
            f"{name} exceeds maximum length ({_MAX_CONTEXT_FIELD_LEN})",
        )
    if not allow_empty and not stripped:
        raise PolicyError(
            400,
            "invalid_session_context",
            f"{name} must be a non-empty string when supplied",
        )
    return stripped


def validate_envelope_version(value: Any) -> str:
    """Validate optional session envelope version (#111)."""
    if value is None:
        return SESSION_ENVELOPE_VERSION
    ver = validate_context_field("envelope_version", value, allow_empty=False)
    if ver not in SUPPORTED_SESSION_ENVELOPE_VERSIONS:
        raise PolicyError(
            400,
            "unsupported_envelope_version",
            f"unsupported session envelope version {ver!r}; "
            f"supported: {sorted(SUPPORTED_SESSION_ENVELOPE_VERSIONS)}",
        )
    return ver


def validate_request_tags(value: Any) -> list[str]:
    """Validate canonical record tags supplied at write boundaries (#111)."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise PolicyError(
            400,
            "invalid_tags",
            "tags must be a JSON array of non-empty strings",
        )
    if len(value) > _MAX_TAGS_COUNT:
        raise PolicyError(
            400,
            "invalid_tags",
            f"tags exceeds maximum count ({_MAX_TAGS_COUNT})",
        )
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise PolicyError(
                400,
                "invalid_tags",
                "each tag must be a non-empty string",
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise PolicyError(
                400,
                "invalid_tags",
                "tags must not contain control characters",
            )
        s = item.strip()
        if not s:
            raise PolicyError(
                400,
                "invalid_tags",
                "each tag must be a non-empty string",
            )
        if len(s) > _MAX_TAG_LEN:
            raise PolicyError(
                400,
                "invalid_tags",
                f"tag exceeds maximum length ({_MAX_TAG_LEN})",
            )
        cleaned.append(s)
    return cleaned


@dataclass(frozen=True)
class ShareApproval:
    """Explicit share approval granting an audience access to selected context (#110)."""

    approval_id: str
    namespace: str
    identifiers: tuple[str, ...] = ()
    memory_ids: tuple[str, ...] = ()
    audience: tuple[str, ...] = ()
    operations: tuple[str, ...] = ("read",)
    version: int = 1
    revoked: bool = False
    secret_action: str | None = None
    private_classification_action: str | None = None

    def __post_init__(self) -> None:
        if self.secret_action is not None:
            _validate_secret_action(self.secret_action)
        if self.private_classification_action is not None:
            _validate_classification_action(self.private_classification_action)

    def allows_row(self, row: dict[str, Any], caller_id: str, operation: str = "read") -> bool:
        if self.revoked:
            return False
        if self.audience and caller_id not in self.audience:
            return False
        if operation not in self.operations:
            return False
        row_ns = str(row.get("namespace") or "")
        if row_ns != self.namespace:
            return False
        if self.memory_ids and str(row.get("id") or "") not in self.memory_ids:
            return False
        return not (self.identifiers and str(row.get("identifier") or "") not in self.identifiers)

    def allows_namespace(self, namespace: str, caller_id: str, operation: str = "read") -> bool:
        if self.revoked:
            return False
        if self.audience and caller_id not in self.audience:
            return False
        if operation not in self.operations:
            return False
        return self.namespace == namespace

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "approval_id": self.approval_id,
            "namespace": self.namespace,
            "identifiers": list(self.identifiers),
            "memory_ids": list(self.memory_ids),
            "audience": list(self.audience),
            "operations": list(self.operations),
            "version": self.version,
            "revoked": self.revoked,
        }
        if self.secret_action is not None:
            d["secret_action"] = self.secret_action
        if self.private_classification_action is not None:
            d["private_classification_action"] = self.private_classification_action
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ShareApproval:
        return cls(
            approval_id=str(data["approval_id"]),
            namespace=str(data.get("namespace", "")),
            identifiers=tuple(data.get("identifiers", ())),
            memory_ids=tuple(data.get("memory_ids", ())),
            audience=tuple(data.get("audience", ())),
            operations=tuple(data.get("operations", ("read",))),
            version=int(data.get("version", 1)),
            revoked=bool(data.get("revoked", False)),
            secret_action=(
                str(data["secret_action"]) if data.get("secret_action") is not None else None
            ),
            private_classification_action=(
                str(data["private_classification_action"])
                if data.get("private_classification_action") is not None
                else None
            ),
        )


@dataclass
class CallerCredential:
    """Credential binding a token to store, namespaces, operations, and session scope."""

    token_hash: str
    caller_id: str
    store_id: str = ""
    namespaces: tuple[str, ...] = ("",)
    operations: tuple[str, ...] = ("read", "write", "export", "hydrate", "promote")
    allowed_sessions: tuple[str, ...] = ()
    allowed_sources: tuple[str, ...] = ()
    allowed_harnesses: tuple[str, ...] = ()
    share_approvals: tuple[ShareApproval, ...] = ()
    is_management: bool = False
    revoked: bool = False
    secret_action: str | None = None
    private_classification_action: str | None = None
    allow_attachments: bool = False
    redact_host_paths: bool = True

    def __post_init__(self) -> None:
        if self.secret_action is not None:
            _validate_secret_action(self.secret_action)
        if self.private_classification_action is not None:
            _validate_classification_action(self.private_classification_action)

    @classmethod
    def from_token(
        cls,
        *,
        token: str,
        caller_id: str,
        store_id: str = "",
        namespaces: Iterable[str] = ("",),
        operations: Iterable[str] = ("read", "write", "export", "hydrate", "promote"),
        allowed_sessions: Iterable[str] = (),
        allowed_sources: Iterable[str] = (),
        allowed_harnesses: Iterable[str] = (),
        share_approvals: Iterable[ShareApproval] = (),
        is_management: bool = False,
        revoked: bool = False,
        secret_action: str | None = None,
        private_classification_action: str | None = None,
        allow_attachments: bool = False,
        redact_host_paths: bool = True,
    ) -> CallerCredential:
        is_mgmt = bool(is_management)
        return cls(
            token_hash=hash_token(token),
            caller_id=caller_id,
            store_id=store_id,
            namespaces=tuple(namespaces),
            operations=tuple(operations),
            allowed_sessions=tuple(allowed_sessions),
            allowed_sources=tuple(allowed_sources),
            allowed_harnesses=tuple(allowed_harnesses),
            share_approvals=tuple(share_approvals),
            is_management=is_mgmt,
            revoked=revoked,
            secret_action=secret_action,
            private_classification_action=private_classification_action,
            allow_attachments=allow_attachments,
            redact_host_paths=redact_host_paths,
        )

    def matches_token(self, token: str) -> bool:
        return hmac.compare_digest(self.token_hash, hash_token(token))

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "token_hash": self.token_hash,
            "caller_id": self.caller_id,
            "store_id": self.store_id,
            "namespaces": list(self.namespaces),
            "operations": list(self.operations),
            "allowed_sessions": list(self.allowed_sessions),
            "allowed_sources": list(self.allowed_sources),
            "allowed_harnesses": list(self.allowed_harnesses),
            "share_approvals": [s.to_dict() for s in self.share_approvals],
            "is_management": self.is_management,
            "revoked": self.revoked,
            "allow_attachments": self.allow_attachments,
            "redact_host_paths": self.redact_host_paths,
        }
        if self.secret_action is not None:
            d["secret_action"] = self.secret_action
        if self.private_classification_action is not None:
            d["private_classification_action"] = self.private_classification_action
        return d

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        default_secret_action: str | None = None,
        default_private_classification_action: str | None = None,
    ) -> CallerCredential:
        token_hash = data.get("token_hash")
        if not token_hash and "token" in data:
            token_hash = hash_token(str(data["token"]))
        is_mgmt = bool(data.get("is_management", False))
        raw_secret = data.get("secret_action", default_secret_action)
        raw_cls = data.get("private_classification_action", default_private_classification_action)
        return cls(
            token_hash=str(token_hash or ""),
            caller_id=str(data["caller_id"]),
            store_id=str(data.get("store_id", "")),
            namespaces=tuple(data.get("namespaces", ("",))),
            operations=tuple(
                data.get("operations", ("read", "write", "export", "hydrate", "promote"))
            ),
            allowed_sessions=tuple(data.get("allowed_sessions", ())),
            allowed_sources=tuple(data.get("allowed_sources", ())),
            allowed_harnesses=tuple(data.get("allowed_harnesses", ())),
            share_approvals=tuple(
                ShareApproval.from_dict(s) for s in data.get("share_approvals", ())
            ),
            is_management=is_mgmt,
            revoked=bool(data.get("revoked", False)),
            secret_action=str(raw_secret) if raw_secret is not None else None,
            private_classification_action=str(raw_cls) if raw_cls is not None else None,
            allow_attachments=bool(data.get("allow_attachments", False)),
            redact_host_paths=bool(data.get("redact_host_paths", True)),
        )


@dataclass(frozen=True)
class SessionEnvelope:
    """Explicit session context envelope for memory writes and handoffs (#111)."""

    caller_id: str
    session_id: str
    source: str
    namespace: str
    store_id: str
    harness_id: str = ""
    envelope_version: str = SESSION_ENVELOPE_VERSION

    def to_provenance_dict(self, existing: dict[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(
            {
                "envelope_version": self.envelope_version,
                "caller_id": self.caller_id,
                "harness_id": self.harness_id,
                "session_id": self.session_id,
                "source": self.source,
                "namespace": self.namespace,
                "store_id": self.store_id,
            }
        )
        return merged


@dataclass
class CallerContext:
    """Resolved per-request caller identity, scope, and session context."""

    authenticated: bool
    policy_enforced: bool
    caller_id: str
    store_id: str
    session_id: str = ""
    harness_id: str = ""
    source: str = ""
    namespace: str | None = None
    credential: CallerCredential | None = None
    idempotency_key: str | None = None
    envelope_version: str = SESSION_ENVELOPE_VERSION
    policy_default_secret_action: str = "redact"
    policy_default_private_classification_action: str = "omit"
    session_mode: str | None = None

    @property
    def effective_write_namespace(self) -> str:
        """Return the namespace to stamp on a write, validating caller permission."""
        if not self.policy_enforced or self.credential is None:
            return self.namespace or ""
        target = (
            self.namespace
            if self.namespace is not None
            else (self.credential.namespaces[0] if self.credential.namespaces else "")
        )
        if target == "*":
            raise PolicyError(
                400,
                "namespace_required",
                "a concrete namespace is required for writes; "
                "'*' is a read wildcard and cannot be used as a write target",
            )
        if not self.can_access_namespace(target, operation="write"):
            raise PolicyError(
                403,
                "scope_denied",
                f"caller {self.caller_id!r} is not permitted to write to namespace {target!r}",
            )
        return target

    def hydrate_target_namespace(self) -> str:
        """Namespace to bind unscoped imported records to ("" = leave as-is)."""
        if not self.policy_enforced or self.credential is None:
            return self.namespace or ""
        if self.namespace is not None:
            return self.effective_write_namespace
        cred = self.credential
        if cred.namespaces and "*" not in cred.namespaces:
            return self.effective_write_namespace
        return ""

    def require_operation(self, operation: str) -> None:
        # Session modes apply with or without a policy (#160): they are the
        # host's own restriction, enforced before any authorization check.
        if self.session_mode == "amnesia":
            raise PolicyError(
                403,
                "session_amnesia",
                "this session runs in amnesia mode; HotMem performs no memory operations for it",
            )
        if self.session_mode == "read-only" and operation != "read":
            raise PolicyError(
                403,
                "session_read_only",
                f"this session is read-only; {operation!r} would change the store",
            )
        if not self.policy_enforced or self.credential is None:
            return
        if operation == "manage":
            if not self.credential.is_management:
                raise PolicyError(
                    403,
                    "management_authority_required",
                    f"caller {self.caller_id!r} lacks management authority",
                )
            return
        if operation not in self.credential.operations:
            # Also check if any share approval grants this operation
            has_share_op = any(
                not s.revoked and operation in s.operations for s in self.credential.share_approvals
            )
            if not has_share_op:
                raise PolicyError(
                    403,
                    "scope_denied",
                    f"caller {self.caller_id!r} is not permitted to perform {operation!r}",
                )
        if self.namespace is not None and not self.can_access_namespace(
            self.namespace, operation=operation
        ):
            raise PolicyError(
                403,
                "scope_denied",
                f"caller {self.caller_id!r} cannot {operation} in namespace {self.namespace!r}",
            )

    def can_access_namespace(self, namespace: str, *, operation: str = "read") -> bool:
        if not self.policy_enforced or self.credential is None:
            return True
        if self.namespace is not None and namespace != self.namespace:
            return False
        if operation in self.credential.operations and (
            "*" in self.credential.namespaces or namespace in self.credential.namespaces
        ):
            return True
        return any(
            s.allows_namespace(namespace, self.caller_id, operation)
            for s in self.credential.share_approvals
        )

    def can_access_row(self, row: dict[str, Any], *, operation: str = "read") -> bool:
        if not self.policy_enforced or self.credential is None:
            return True
        row_ns = str(row.get("namespace") or "")
        if self.namespace is not None and row_ns != self.namespace:
            return False
        if operation in self.credential.operations and (
            "*" in self.credential.namespaces or row_ns in self.credential.namespaces
        ):
            return True
        return any(
            s.allows_row(row, self.caller_id, operation) for s in self.credential.share_approvals
        )

    @property
    def redact_host_paths_enabled(self) -> bool:
        if not self.policy_enforced:
            return False
        if self.credential is None:
            return True
        return self.credential.redact_host_paths

    @property
    def allow_attachments_enabled(self) -> bool:
        if not self.policy_enforced:
            return True
        if self.credential is None:
            return False
        return bool(self.credential.allow_attachments or self.credential.is_management)

    def sanitize_source_uri(
        self, source_uri: str | None, *, base_dir: str | Path | None = None
    ) -> str:
        """Sanitize ``source_uri`` so raw host paths are never disclosed under policy."""
        raw = str(source_uri or "")
        if not raw or not self.redact_host_paths_enabled:
            return raw
        candidate = raw
        if raw[:7].lower() == "file://":
            from urllib.parse import unquote

            rest = unquote(raw[7:])
            if rest.lower().startswith("localhost/"):
                rest = "/" + rest[len("localhost/") :]
            if len(rest) > 3 and rest[0] == "/" and rest[2] == ":":
                # file:///C:/... -> C:/... (Windows drive path)
                rest = rest[1:]
            candidate = rest
        elif "://" in raw:
            from urllib.parse import urlparse

            scheme = (urlparse(raw).scheme or "").lower()
            if scheme:
                # Non-local URIs are not host filesystem paths: preserve them
                # verbatim rather than collapsing ``://`` through Path().
                return raw
        p = Path(candidate)
        if base_dir is not None:
            try:
                base_resolved = Path(base_dir).resolve()
                resolved = (base_resolved / p).resolve() if not p.is_absolute() else p.resolve()
                if resolved == base_resolved or base_resolved in resolved.parents:
                    rel = resolved.relative_to(base_resolved).as_posix()
                    return "" if rel == "." else rel
            except Exception:
                return ""
            return ""
        if p.is_absolute() or raw.startswith("file://") or ".." in p.parts:
            return ""
        return raw

    def effective_disclosure_actions(
        self, row: dict[str, Any], *, operation: str = "read"
    ) -> tuple[str, str]:
        """Return ``(secret_action, private_classification_action)`` for ``row``."""
        if not self.policy_enforced or self.credential is None:
            return ("allow", "allow")
        row_ns = str(row.get("namespace") or "")
        is_direct = operation in self.credential.operations and (
            "*" in self.credential.namespaces or row_ns in self.credential.namespaces
        )
        matched_share: ShareApproval | None = None
        for share in self.credential.share_approvals:
            if share.allows_row(row, self.caller_id, operation):
                matched_share = share
                break

        if matched_share is not None and not is_direct:
            secret_action = (
                matched_share.secret_action
                or self.credential.secret_action
                or self.policy_default_secret_action
            )
            cls_action = (
                matched_share.private_classification_action
                or self.credential.private_classification_action
                or self.policy_default_private_classification_action
            )
            return (secret_action, cls_action)

        # Direct namespace access (with optional share override if present)
        secret_action = (
            (matched_share.secret_action if matched_share else None)
            or self.credential.secret_action
            or "allow"
        )
        cls_action = (
            (matched_share.private_classification_action if matched_share else None)
            or self.credential.private_classification_action
            or "allow"
        )
        return (secret_action, cls_action)

    def apply_disclosure_to_row(
        self,
        row: dict[str, Any],
        *,
        report: DisclosureReport | None = None,
        operation: str = "read",
    ) -> dict[str, Any] | None:
        """Apply classification and secret/PII disclosure policy to one row (#110).

        Returns a (possibly redacted) copy of ``row``, or ``None`` if omitted.
        Raises :class:`PolicyError` (403 ``policy_disclosure_blocked``) when
        configured to fail closed. Never echoes raw secret values in errors or
        reports.
        """
        if not self.policy_enforced or self.credential is None:
            return dict(row)

        secret_action, cls_action = self.effective_disclosure_actions(row, operation=operation)
        row_id = str(row.get("id") or row.get("memory_id") or "")
        identifier = str(row.get("identifier") or "")

        meta_obj: dict[str, Any] = {}
        if isinstance(row.get("metadata"), dict):
            meta_obj = dict(row["metadata"])
        elif isinstance(row.get("metadata_json"), str) and row.get("metadata_json"):
            try:
                parsed = json.loads(row["metadata_json"])
                if isinstance(parsed, dict):
                    meta_obj = parsed
            except (json.JSONDecodeError, TypeError):
                meta_obj = {}

        tags_list: list[Any] = []
        raw_tags = row.get("tags")
        if isinstance(raw_tags, list):
            tags_list = raw_tags
        elif isinstance(raw_tags, str) and raw_tags:
            try:
                parsed_tags = json.loads(raw_tags)
                if isinstance(parsed_tags, list):
                    tags_list = parsed_tags
            except (json.JSONDecodeError, TypeError):
                tags_list = []

        if _is_private_classified(meta_obj, tags_list):
            if cls_action == "fail_closed":
                raise PolicyError(
                    403,
                    "policy_disclosure_blocked",
                    f"policy blocked disclosure of private-classified memory {row_id!r}",
                    detail={
                        "reason": "private_classification",
                        "memory_id": row_id,
                    },
                )
            if cls_action == "omit":
                if report is not None:
                    report.record_omission(
                        memory_id=row_id,
                        identifier=identifier,
                        reason="policy_classification",
                    )
                return None

        if secret_action == "allow":
            return dict(row)

        out = dict(row)
        field_hits: list[tuple[str, str, int]] = []

        for text_field in (
            "fact_text",
            "fact_summary",
            "content",
            "identifier",
            "source",
            "source_uri",
        ):
            val = out.get(text_field)
            if isinstance(val, str) and val:
                redacted_val, hits = scan_and_redact_text(val)
                if hits:
                    out[text_field] = redacted_val
                    for pat_name, cnt in hits:
                        field_hits.append((text_field, pat_name, cnt))

        if meta_obj:
            redacted_meta, meta_hits = _redact_metadata_obj(meta_obj)
            if meta_hits:
                for pat_name, cnt in meta_hits:
                    field_hits.append(("metadata", pat_name, cnt))
                if "metadata" in out and isinstance(out["metadata"], dict):
                    out["metadata"] = redacted_meta
                if "metadata_json" in out:
                    out["metadata_json"] = json.dumps(redacted_meta)

        prov_obj: Any = out.get("provenance")
        if prov_obj is None and isinstance(out.get("provenance_json"), str):
            try:
                parsed_prov = json.loads(out["provenance_json"])
            except (json.JSONDecodeError, TypeError):
                parsed_prov = None
            if isinstance(parsed_prov, (dict, list)):
                prov_obj = parsed_prov
        if prov_obj is not None:
            redacted_prov, prov_hits = _redact_metadata_obj(prov_obj)
            if prov_hits:
                for pat_name, cnt in prov_hits:
                    field_hits.append(("provenance", pat_name, cnt))
                if "provenance" in out:
                    out["provenance"] = redacted_prov
                if "provenance_json" in out:
                    out["provenance_json"] = json.dumps(redacted_prov)

        tags_obj: Any = out.get("tags")
        if isinstance(tags_obj, str) and tags_obj:
            try:
                tags_obj = json.loads(tags_obj)
            except (json.JSONDecodeError, TypeError):
                tags_obj = None
        if isinstance(tags_obj, (list, dict)):
            redacted_tags, tag_hits = _redact_metadata_obj(tags_obj)
            if tag_hits:
                for pat_name, cnt in tag_hits:
                    field_hits.append(("tags", pat_name, cnt))
                out["tags"] = (
                    json.dumps(redacted_tags) if isinstance(out.get("tags"), str) else redacted_tags
                )

        if not field_hits:
            return out

        matched_patterns = sorted({pat for _, pat, _ in field_hits})
        if secret_action == "fail_closed":
            raise PolicyError(
                403,
                "policy_disclosure_blocked",
                f"policy blocked disclosure of secret/PII pattern(s) in memory {row_id!r}",
                detail={
                    "reason": "secret_detected",
                    "patterns": matched_patterns,
                    "memory_id": row_id,
                },
            )
        if secret_action == "omit":
            if report is not None:
                report.record_omission(
                    memory_id=row_id,
                    identifier=identifier,
                    reason="policy_secret_omitted",
                    patterns=matched_patterns,
                )
            return None

        # secret_action == "redact"
        if report is not None:
            report.redacted_records += 1
            for field_name, pat_name, cnt in field_hits:
                report.record_redaction(
                    memory_id=row_id,
                    field_name=field_name,
                    pattern=pat_name,
                    count=cnt,
                )
        return out

    def filter_rows(
        self, rows: Iterable[dict[str, Any]], *, operation: str = "read"
    ) -> list[dict[str, Any]]:
        if not self.policy_enforced or self.credential is None:
            if self.namespace is not None:
                return [r for r in rows if str(r.get("namespace") or "") == self.namespace]
            return list(rows)
        return [r for r in rows if self.can_access_row(r, operation=operation)]

    def build_session_envelope(
        self,
        *,
        namespace: str,
        request_source: str = "",
        request_harness_id: str | None = None,
        request_session_id: str | None = None,
        request_envelope_version: str | None = None,
    ) -> SessionEnvelope | None:
        effective_source = self.source or request_source
        effective_harness = (
            request_harness_id if request_harness_id is not None else self.harness_id
        )
        effective_session = (
            request_session_id if request_session_id is not None else self.session_id
        )
        effective_version = request_envelope_version or self.envelope_version
        if not (
            self.policy_enforced
            or self.authenticated
            or effective_session
            or effective_harness
            or namespace
        ):
            return None
        return SessionEnvelope(
            caller_id=self.caller_id or "anonymous",
            harness_id=effective_harness,
            session_id=effective_session,
            source=effective_source,
            namespace=namespace,
            store_id=self.store_id,
            envelope_version=effective_version,
        )


@dataclass
class PolicyConfig:
    """Runtime policy configuration for store identity, credentials, and scopes."""

    store_id: str = ""
    require_auth: bool = False
    credentials: list[CallerCredential] = field(default_factory=list)
    revision: int = 1
    default_secret_action: str = "redact"
    default_private_classification_action: str = "omit"

    def __post_init__(self) -> None:
        _validate_secret_action(self.default_secret_action)
        _validate_classification_action(self.default_private_classification_action)

    def remote_exposure_problem(self) -> str | None:
        """Return why this policy cannot guard remote exposure, or None (#162).

        Remote mode needs the explicit ``require_auth: true`` field and at
        least one usable credential: not revoked and carrying a token digest.
        The message never includes credential values.
        """
        if not self.require_auth:
            return "policy does not set require_auth: true"
        if not any(c.token_hash and not c.revoked for c in self.credentials):
            return "policy has no active (non-revoked) credential with a token"
        return None

    def revoke_caller(self, caller_id: str) -> int:
        """Revoke all credentials and share approvals for ``caller_id``."""
        count = 0
        for idx, cred in enumerate(self.credentials):
            if cred.caller_id == caller_id and not cred.revoked:
                cred.revoked = True
                count += 1
            updated_shares = []
            changed = False
            for s in cred.share_approvals:
                if caller_id in s.audience and not s.revoked:
                    updated_shares.append(
                        ShareApproval(
                            approval_id=s.approval_id,
                            namespace=s.namespace,
                            identifiers=s.identifiers,
                            memory_ids=s.memory_ids,
                            audience=s.audience,
                            operations=s.operations,
                            version=s.version,
                            revoked=True,
                            secret_action=s.secret_action,
                            private_classification_action=s.private_classification_action,
                        )
                    )
                    changed = True
                    count += 1
                else:
                    updated_shares.append(s)
            if changed:
                self.credentials[idx].share_approvals = tuple(updated_shares)
        self.revision += 1
        return count

    def revoke_share_approval(self, approval_id: str) -> int:
        """Revoke a specific ShareApproval by ID across all credentials."""
        count = 0
        for cred in self.credentials:
            updated = []
            for s in cred.share_approvals:
                if s.approval_id == approval_id and not s.revoked:
                    updated.append(
                        ShareApproval(
                            approval_id=s.approval_id,
                            namespace=s.namespace,
                            identifiers=s.identifiers,
                            memory_ids=s.memory_ids,
                            audience=s.audience,
                            operations=s.operations,
                            version=s.version,
                            revoked=True,
                            secret_action=s.secret_action,
                            private_classification_action=s.private_classification_action,
                        )
                    )
                    count += 1
                else:
                    updated.append(s)
            cred.share_approvals = tuple(updated)
        self.revision += 1
        return count

    def _claimed_sessions_of_others(self, caller_id: str) -> set[str]:
        out: set[str] = set()
        for c in self.credentials:
            if c.caller_id != caller_id:
                out.update(c.allowed_sessions)
        return out

    def _claimed_sources_of_others(self, caller_id: str) -> set[str]:
        out: set[str] = set()
        for c in self.credentials:
            if c.caller_id != caller_id:
                out.update(c.allowed_sources)
        return out

    def _claimed_harnesses_of_others(self, caller_id: str) -> set[str]:
        out: set[str] = set()
        for c in self.credentials:
            if c.caller_id != caller_id:
                out.update(c.allowed_harnesses)
        return out

    def validate_write_source(self, ctx: CallerContext, source: str | None) -> None:
        """Reject source attribution the credential is not entitled to claim (#111)."""
        if source is not None and source != "":
            source = validate_context_field("source", source, allow_empty=False)
        if not source:
            return
        if ctx.source and source != ctx.source:
            if ctx.policy_enforced:
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"request payload source {source!r} conflicts with "
                    f"session header source {ctx.source!r}",
                )
            raise PolicyError(
                400,
                "context_conflict",
                f"request payload source {source!r} conflicts with "
                f"session header source {ctx.source!r}",
            )
        if not ctx.policy_enforced or ctx.credential is None:
            return
        cred = ctx.credential
        if cred.allowed_sources and source not in cred.allowed_sources:
            raise PolicyError(
                403,
                "session_impersonation_denied",
                f"source {source!r} is not permitted for caller {ctx.caller_id!r}",
            )
        if source in self._claimed_sources_of_others(ctx.caller_id):
            raise PolicyError(
                403,
                "session_impersonation_denied",
                f"source {source!r} belongs to another caller",
            )

    def validate_write_session_and_harness(
        self,
        ctx: CallerContext,
        *,
        session_id: str | None = None,
        harness_id: str | None = None,
        envelope_version: str | None = None,
        caller_id_claim: str | None = None,
    ) -> tuple[str, str, str]:
        """Resolve and validate per-write session/harness/version overrides (#111)."""
        if caller_id_claim is not None:
            claimed = validate_context_field("caller_id", caller_id_claim, allow_empty=False)
            allowed_claims = (
                {ctx.caller_id} if ctx.policy_enforced else {ctx.caller_id, "anonymous"}
            )
            if claimed not in allowed_claims:
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"caller {ctx.caller_id!r} cannot impersonate caller_id {claimed!r}",
                )

        effective_version = ctx.envelope_version
        if envelope_version is not None:
            body_version = validate_envelope_version(envelope_version)
            if ctx.envelope_version and body_version != ctx.envelope_version:
                raise PolicyError(
                    400,
                    "context_conflict",
                    f"request payload envelope_version {body_version!r} conflicts with "
                    f"header envelope_version {ctx.envelope_version!r}",
                )
            effective_version = body_version

        effective_session = ctx.session_id
        if session_id is not None:
            body_session = validate_context_field("session_id", session_id, allow_empty=False)
            if ctx.session_id and body_session != ctx.session_id:
                raise PolicyError(
                    400,
                    "context_conflict",
                    f"request payload session_id {body_session!r} conflicts with "
                    f"header session_id {ctx.session_id!r}",
                )
            effective_session = body_session

        effective_harness = ctx.harness_id
        if harness_id is not None:
            body_harness = validate_context_field("harness_id", harness_id, allow_empty=False)
            if ctx.harness_id and body_harness != ctx.harness_id:
                raise PolicyError(
                    400,
                    "context_conflict",
                    f"request payload harness_id {body_harness!r} conflicts with "
                    f"header harness_id {ctx.harness_id!r}",
                )
            effective_harness = body_harness

        if ctx.policy_enforced and ctx.credential is not None:
            cred = ctx.credential
            if effective_session:
                if cred.allowed_sessions and effective_session not in cred.allowed_sessions:
                    raise PolicyError(
                        403,
                        "session_impersonation_denied",
                        f"session {effective_session!r} is not permitted for "
                        f"caller {ctx.caller_id!r}",
                    )
                if effective_session in self._claimed_sessions_of_others(ctx.caller_id):
                    raise PolicyError(
                        403,
                        "session_impersonation_denied",
                        f"session {effective_session!r} belongs to another caller",
                    )
            if effective_harness:
                if cred.allowed_harnesses and effective_harness not in cred.allowed_harnesses:
                    raise PolicyError(
                        403,
                        "session_impersonation_denied",
                        f"harness {effective_harness!r} is not permitted for "
                        f"caller {ctx.caller_id!r}",
                    )
                if effective_harness in self._claimed_harnesses_of_others(ctx.caller_id):
                    raise PolicyError(
                        403,
                        "session_impersonation_denied",
                        f"harness {effective_harness!r} belongs to another caller",
                    )

        return effective_session, effective_harness, effective_version

    def resolve_request(
        self,
        *,
        runtime_store_id: str,
        token: str | None = None,
        requested_store_id: str | None = None,
        session_id: str | None = None,
        harness_id: str | None = None,
        source: str | None = None,
        namespace: str | None = None,
        actor: str | None = None,
        idempotency_key: str | None = None,
        envelope_version: str | None = None,
        caller_id_claim: str | None = None,
    ) -> CallerContext:
        """Authenticate and authorize request metadata, returning a CallerContext."""
        active_store_id = self.store_id or runtime_store_id
        resolved_version = validate_envelope_version(envelope_version)
        clean_harness = (
            validate_context_field("harness_id", harness_id, allow_empty=False)
            if (harness_id is not None and harness_id != "")
            else ""
        )
        clean_source = (
            validate_context_field("source", source, allow_empty=False)
            if (source is not None and source != "")
            else ""
        )
        # Preserve session_required (400) for empty/whitespace X-HotMem-Session-Id on writes,
        # while rejecting control chars or overlong strings immediately.
        clean_session = validate_context_field("session_id", session_id, allow_empty=True)
        clean_namespace = validate_context_field("namespace", namespace, allow_empty=True) or None
        clean_actor = (
            validate_context_field("actor", actor, allow_empty=False)
            if (actor is not None and actor != "")
            else None
        )
        clean_caller_claim = (
            validate_context_field("caller_id", caller_id_claim, allow_empty=False)
            if caller_id_claim is not None
            else None
        )
        namespace = clean_namespace

        enforced = self.require_auth or bool(self.credentials) or (token is not None)
        if not enforced:
            # No credential boundary (embedded/local operator): the store
            # selection is still checked, and there is nothing to authenticate.
            if requested_store_id and active_store_id and requested_store_id != active_store_id:
                msg = (
                    f"requested store {requested_store_id!r} does not match "
                    f"active store {active_store_id!r}"
                )
                raise PolicyError(
                    409,
                    "store_mismatch",
                    msg,
                    detail={
                        "expected_store_id": requested_store_id,
                        "actual_store_id": active_store_id,
                    },
                )
            effective_caller = clean_actor or "embedded"
            if clean_caller_claim and clean_caller_claim not in (effective_caller, "anonymous"):
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"unauthenticated request cannot claim caller_id {clean_caller_claim!r}",
                )
            return CallerContext(
                authenticated=False,
                policy_enforced=False,
                caller_id=effective_caller,
                store_id=active_store_id,
                session_id=clean_session,
                harness_id=clean_harness,
                source=clean_source,
                namespace=namespace,
                credential=None,
                idempotency_key=idempotency_key,
                envelope_version=resolved_version,
            )

        if not token:
            raise PolicyError(
                401,
                "missing_credential",
                "daemon policy requires an authenticated bearer or X-HotMem-Token credential",
            )

        matched: CallerCredential | None = None
        for cred in self.credentials:
            if cred.matches_token(token):
                matched = cred
                break

        if matched is None:
            raise PolicyError(
                401,
                "invalid_credential",
                "provided credential is not recognized by this daemon",
            )

        if matched.revoked:
            raise PolicyError(
                403,
                "revoked_credential",
                f"credential for caller {matched.caller_id!r} has been revoked",
            )

        # Store identity is disclosed only after the caller is authenticated
        # (an unauthenticated store-id oracle is itself a leak).
        if requested_store_id and active_store_id and requested_store_id != active_store_id:
            msg = (
                f"requested store {requested_store_id!r} does not match "
                f"active store {active_store_id!r}"
            )
            raise PolicyError(
                409,
                "store_mismatch",
                msg,
                detail={
                    "expected_store_id": requested_store_id,
                    "actual_store_id": active_store_id,
                },
            )

        if matched.store_id and active_store_id and matched.store_id != active_store_id:
            msg = (
                f"credential bound to store {matched.store_id!r}, "
                f"active store is {active_store_id!r}"
            )
            raise PolicyError(
                409,
                "store_mismatch",
                msg,
            )

        # Actor / session / source / harness impersonation checks (#110 / #111)
        if clean_actor and clean_actor != matched.caller_id:
            raise PolicyError(
                403,
                "session_impersonation_denied",
                f"caller {matched.caller_id!r} cannot impersonate actor {clean_actor!r}",
            )

        if clean_caller_claim and clean_caller_claim != matched.caller_id:
            raise PolicyError(
                403,
                "session_impersonation_denied",
                f"caller {matched.caller_id!r} cannot impersonate caller_id {clean_caller_claim!r}",
            )

        if clean_session:
            if matched.allowed_sessions and clean_session not in matched.allowed_sessions:
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"session {clean_session!r} is not permitted for caller {matched.caller_id!r}",
                )
            if clean_session in self._claimed_sessions_of_others(matched.caller_id):
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"session {clean_session!r} belongs to another caller",
                )

        if clean_source:
            if matched.allowed_sources and clean_source not in matched.allowed_sources:
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"source {clean_source!r} is not permitted for caller {matched.caller_id!r}",
                )
            if clean_source in self._claimed_sources_of_others(matched.caller_id):
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"source {clean_source!r} belongs to another caller",
                )

        if clean_harness:
            if matched.allowed_harnesses and clean_harness not in matched.allowed_harnesses:
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"harness {clean_harness!r} is not permitted for caller {matched.caller_id!r}",
                )
            if clean_harness in self._claimed_harnesses_of_others(matched.caller_id):
                raise PolicyError(
                    403,
                    "session_impersonation_denied",
                    f"harness {clean_harness!r} belongs to another caller",
                )

        return CallerContext(
            authenticated=True,
            policy_enforced=True,
            caller_id=matched.caller_id,
            store_id=active_store_id,
            session_id=clean_session,
            harness_id=clean_harness,
            source=clean_source,
            namespace=namespace,
            credential=matched,
            idempotency_key=idempotency_key,
            envelope_version=resolved_version,
            policy_default_secret_action=self.default_secret_action,
            policy_default_private_classification_action=(
                self.default_private_classification_action
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "require_auth": self.require_auth,
            "revision": self.revision,
            "default_secret_action": self.default_secret_action,
            "default_private_classification_action": self.default_private_classification_action,
            "credentials": [c.to_dict() for c in self.credentials],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PolicyConfig:
        raw_secret = data.get("default_secret_action")
        raw_cls = data.get("default_private_classification_action")
        default_secret = str(raw_secret) if raw_secret is not None else "redact"
        default_cls = str(raw_cls) if raw_cls is not None else "omit"
        return cls(
            store_id=str(data.get("store_id", "")),
            require_auth=bool(data.get("require_auth", False)),
            revision=int(data.get("revision", 1)),
            default_secret_action=default_secret,
            default_private_classification_action=default_cls,
            credentials=[
                # Top-level defaults are applied to shared access at request
                # time; direct self-owned access keeps its documented "allow"
                # fallback unless the credential sets an action explicitly.
                CallerCredential.from_dict(c)
                for c in data.get("credentials", ())
            ],
        )

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    @classmethod
    def load(cls, path: str | Path) -> PolicyConfig:
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls.from_dict(data)

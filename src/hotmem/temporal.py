"""Opt-in business validity and recorded time, separate from store lifecycle."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

TIME_FIELDS = ("valid_from", "valid_until", "recorded_at")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:[0-5]\d)")


class TemporalConflictError(ValueError):
    """An existing record identity carries different temporal facts."""


def normalize_timestamp(value: str | None, field: str) -> str | None:
    """Return fixed-width UTC text so SQLite's binary comparison orders instants."""
    if value is None:
        return None
    if isinstance(value, str) and _TIMESTAMP.fullmatch(value) and not value.endswith("-00:00"):
        try:
            return (
                datetime.fromisoformat(value)
                .astimezone(UTC)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )
        except (ValueError, OverflowError):
            pass
    raise ValueError(f"{field} must be an RFC 3339 timestamp with an explicit timezone")


def normalize_temporal(
    valid_from: str | None = None,
    valid_until: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, str]:
    """Normalize opt-in fields without inferring any value from store timestamps."""
    start = normalize_timestamp(valid_from, "valid_from")
    end = normalize_timestamp(valid_until, "valid_until")
    recorded = normalize_timestamp(recorded_at, "recorded_at")
    if end is not None and (start is None or end <= start):
        raise ValueError("valid_until requires an earlier valid_from")
    return {
        name: value
        for name, value in zip(TIME_FIELDS, (start, end, recorded), strict=True)
        if value is not None
    }


def temporal_values(record: Mapping[str, Any]) -> dict[str, str]:
    """Read the present temporal fields from an already normalized record."""
    return {name: record[name] for name in TIME_FIELDS if record.get(name) is not None}


def require_same_temporal(stored: Mapping[str, Any], incoming: Mapping[str, Any]) -> None:
    """An untimed retry makes no assertion; an explicit mismatch is a conflict."""
    times = temporal_values(incoming)
    if times and times != temporal_values(stored):
        raise TemporalConflictError("existing record has different temporal values")

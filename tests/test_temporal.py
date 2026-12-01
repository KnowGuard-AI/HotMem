"""Small executable fixtures for HotMem's two independent clocks (#142)."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from hotmem.db import MemoryDB
from hotmem.temporal import (
    TIME_FIELDS,
    TemporalConflictError,
    normalize_temporal,
    normalize_timestamp,
)

CLAIMS = (
    {
        "id": "claim-a",
        "identifier": "contract",
        "fact_text": "The original contract applies.",
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2026-04-01T00:00:00Z",
        "recorded_at": "2026-01-05T00:00:00Z",
    },
    {
        "id": "claim-b",
        "identifier": "contract",
        "fact_text": "The second contract also applies.",
        "valid_from": "2026-03-01T00:00:00Z",
        "valid_until": "2026-06-01T00:00:00Z",
        "recorded_at": "2026-04-10T00:00:00Z",
    },
)


def assert_two_clocks(db: MemoryDB) -> None:
    for valid, known, expected in (
        ("2026-03-15", "2026-04-01", ["claim-a"]),
        ("2026-03-15", "2026-04-10", ["claim-a", "claim-b"]),
        ("2026-04-01", "2026-04-10", ["claim-b"]),
    ):
        rows = db.list_by_identifier(
            "contract", valid_as_of=valid + "T00:00:00Z", known_as_of=known + "T00:00:00Z"
        )
        assert [row["id"] for row in rows] == expected


def seed_claims(db: MemoryDB) -> None:
    for claim in CLAIMS:
        db.insert(embedding=b"", created_at="2026-05-01T00:00:00Z", **claim)


def test_two_clocks_survive_reopening(tmp_path):
    path = tmp_path / "memories.db"
    with closing(MemoryDB(path)) as db:
        seed_claims(db)
        assert_two_clocks(db)
    with closing(MemoryDB(path, read_only=True)) as db:
        assert_two_clocks(db)


def test_missing_time_filters_independently(tmp_db):
    tmp_db.insert(id="legacy", identifier="x", fact_text="old", embedding=b"")
    tmp_db.insert(
        id="open",
        identifier="x",
        fact_text="open",
        embedding=b"",
        valid_from="2026-01-01T00:00:00Z",
    )
    tmp_db.insert(
        id="known",
        identifier="x",
        fact_text="known",
        embedding=b"",
        recorded_at="2026-01-01T00:00:00Z",
    )
    assert [r["id"] for r in tmp_db.list_by_identifier("x")] == ["legacy", "open", "known"]
    assert [
        r["id"] for r in tmp_db.list_by_identifier("x", valid_as_of="2026-01-01T00:00:00Z")
    ] == ["open"]
    assert [
        r["id"] for r in tmp_db.list_by_identifier("x", known_as_of="2026-01-01T00:00:00Z")
    ] == ["known"]
    assert not any(name in tmp_db.list_by_identifier("x")[0] for name in TIME_FIELDS)


def test_legacy_readonly_and_writable_migration(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(MemoryDB(path)) as db:
        db.insert(id="legacy", identifier="x", fact_text="legacy", embedding=b"")
    with closing(sqlite3.connect(path)) as conn:
        for name in TIME_FIELDS:
            conn.execute(f"ALTER TABLE memories DROP COLUMN {name}")
    with closing(MemoryDB(path, read_only=True)) as db:
        assert db.get_memory("legacy")["fact_text"] == "legacy"
        assert db.list_by_identifier("x")[0]["id"] == "legacy"
        assert db.list_by_identifier("x", known_as_of="2026-05-01T00:00:00Z") == []
    with closing(MemoryDB(path)) as db:
        assert all(db.get_memory("legacy")[name] is None for name in TIME_FIELDS)
        seed_claims(db)
        assert_two_clocks(db)


def test_same_identity_timed_retry_and_conflict(tmp_db):
    first = CLAIMS[0]
    tmp_db.insert(embedding=b"", content_hash="same-hash", **first)
    tmp_db.insert(embedding=b"", content_hash="same-hash", **{**first, "id": "retry"})
    with pytest.raises(TemporalConflictError):
        tmp_db.insert(
            embedding=b"",
            content_hash="same-hash",
            **{**first, "id": "conflict", "recorded_at": "2026-02-01T00:00:00Z"},
        )
    assert tmp_db.count() == 1
    assert tmp_db.get_memory("claim-a")["recorded_at"] == "2026-01-05T00:00:00.000000Z"


def test_normalization_and_invalid_times():
    assert normalize_timestamp("2026-02-01T01:00:00.1+01:00", "cutoff") == (
        "2026-02-01T00:00:00.100000Z"
    )
    for value in ("2026-02-01", "2026-02-01T00:00:00", "2026-02-01T00:00:00.0000001Z"):
        with pytest.raises(ValueError, match="cutoff"):
            normalize_timestamp(value, "cutoff")
    with pytest.raises(ValueError, match="earlier"):
        normalize_temporal(valid_until="2026-03-01T00:00:00Z")
    with pytest.raises(ValueError, match="earlier"):
        normalize_temporal("2026-03-02T00:00:00Z", "2026-03-01T00:00:00Z")

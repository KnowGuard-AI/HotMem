"""Explicit forward relationships. No inference, reverse index or persistent cache."""

from hotmem.db import MemoryDB
from hotmem.events import update_memory_record
from hotmem.interchange.fingerprint import lineage_record_fingerprint
from hotmem.memory import checked_memory_id


def set_links(
    db: MemoryDB,
    memory_id: str,
    *,
    expected: str,
    parent_memory: str = "",
    related_memories: list[str] | None = None,
) -> str:
    """Replace links on a trusted embedded connection; return the new CAS token."""
    related = [] if related_memories is None else related_memories
    if not isinstance(related, list) or len(related) > 64 or not isinstance(parent_memory, str):
        raise ValueError("expected one parent and up to 64 related IDs")
    ids = [memory_id, *([parent_memory] if parent_memory else []), *related]
    for value in ids:
        checked_memory_id(value)
    if len(set(ids)) != len(ids):
        raise ValueError("self or duplicate relationship")
    # Lock before checking both the source pre-image and target scope.
    db._conn.execute("BEGIN IMMEDIATE")
    try:
        rows = list(db.walk_rows(ids))
        if len(rows) != len(ids) or len({r["namespace"] for r in rows}) != 1:
            raise ValueError("relationship endpoint unavailable in namespace")
        if lineage_record_fingerprint(db.get_memory(memory_id)) != expected:
            raise ValueError("stale relationship precondition")
        update_memory_record(
            db,
            memory_id,
            parent_memory=parent_memory,
            related_memories=related,
            reason="set_links",
            _commit=False,
        )
        token = lineage_record_fingerprint(db.get_memory(memory_id))
        db.commit()
        return token
    except BaseException:
        db.rollback()
        raise

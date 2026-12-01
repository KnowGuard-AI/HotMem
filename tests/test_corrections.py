import pytest

from hotmem.corrections import write_correction

START = "2026-01-01T00:00:00Z"
RECORDED = "2026-02-01T00:00:00Z"
CORRECTED = "2026-03-01T00:00:00Z"


def seed(db):
    db.insert(
        "a",
        "claim",
        "Original",
        b"",
        namespace="team",
        valid_from=START,
        recorded_at=RECORDED,
    )


def correct(db, **changes):
    arguments = dict(
        version_id="b",
        supersedes="a",
        namespace="team",
        identifier="claim",
        fact="Corrected",
        recorded_at=CORRECTED,
        valid_from=RECORDED,
    )
    return write_correction(db, **{**arguments, **changes})


def test_write_preserves_prior_and_retries(tmp_db):
    seed(tmp_db)
    before = tmp_db.get_memory("a")
    assert correct(tmp_db)["id"] == "b"
    assert correct(tmp_db)["id"] == "b"
    with pytest.raises(ValueError, match="different content"):
        correct(tmp_db, fact="Conflicting retry")
    assert tmp_db.count() == 2
    assert tmp_db.get_memory("a") == before


@pytest.mark.parametrize(
    "changes",
    [
        {"supersedes": "missing"},
        {"supersedes": "b"},
        {"namespace": "other"},
        {"identifier": "another claim"},
        {"recorded_at": RECORDED},
    ],
)
def test_invalid_link_is_rejected(tmp_db, changes):
    seed(tmp_db)
    with pytest.raises(ValueError):
        correct(tmp_db, **changes)
    assert tmp_db.count() == 1

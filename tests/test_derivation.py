from hotmem.derivation import DERIVATION_KEY

STAMP = "2026-03-01T00:00:00Z"


def add(client, name, **fields):
    response = client.post("/v1/add", json={"identifier": name, "fact": name, **fields})
    return response.raise_for_status().json()


def create_summary(client):
    original = add(client, "claim", recorded_at="2026-01-01T00:00:00Z")
    first = (
        client.post(
            "/v1/corrections",
            json={
                "version_id": "claim-v2",
                "supersedes": original["memory_id"],
                "identifier": "claim",
                "fact": "Corrected claim",
                "recorded_at": STAMP,
            },
        )
        .raise_for_status()
        .json()
    )
    second = add(client, "episode")
    envelope = {
        "sources": [
            {"memory_id": first["memory_id"], "revision": "episode-r2"},
            {"memory_id": second["memory_id"], "content_hash": second["content_hash"]},
        ],
        "operation": "summarize",
        "operation_version": "1",
        "recorded_at": STAMP,
        "model_id": "producer/model",
        "review": {"reference": "review-system/decision/7", "status": "reported"},
    }
    summary = add(client, "summary", metadata={DERIVATION_KEY: envelope})
    return summary["memory_id"], envelope


def test_derivation_write_pins_exact_source_versions(app_client):
    summary, expected = create_summary(app_client)
    response = app_client.get(f"/v1/memory/{summary}").raise_for_status().json()
    assert response["metadata"][DERIVATION_KEY] == expected
    bad = {**expected, "sources": [{"memory_id": ""}]}
    response = app_client.post(
        "/v1/add",
        json={"identifier": "invalid", "fact": "invalid", "metadata": {DERIVATION_KEY: bad}},
    )
    assert response.status_code == 400
    assert app_client.get("/v1/memories", params={"identifier": "invalid"}).json()["count"] == 0


def test_derivation_write_conflict_preserves_first_envelope(app_client):
    summary, expected = create_summary(app_client)
    response = app_client.post(
        "/v1/add",
        json={
            "identifier": "summary",
            "fact": "summary",
            "metadata": {DERIVATION_KEY: {**expected, "operation": "other"}},
        },
    )
    assert response.status_code == 409
    detail = app_client.get(f"/v1/memory/{summary}").raise_for_status().json()
    assert detail["metadata"][DERIVATION_KEY] == expected

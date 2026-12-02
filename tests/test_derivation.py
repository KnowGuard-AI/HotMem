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


def test_derivation_detail_reports_stale_deleted_and_bounded_sources(app_client):

    summary, expected = create_summary(app_client)
    runtime = app_client.app.state.runtime
    ctx = runtime.resolve_caller()
    first, second = expected["sources"]
    result = runtime.derivation_detail(ctx, summary, limit=1)
    assert result["total_sources"] == 2 and result["truncated"]
    assert result["derivation"]["sources"] == [{"reference": first, "state": "resolved"}]
    with runtime._write_slot() as db:
        db._conn.execute(
            "UPDATE memories SET content_hash = ? WHERE id = ?", ("a" * 64, second["memory_id"])
        )
        db.delete_memory_row(first["memory_id"])
        db.record_tombstone(memory_id=first["memory_id"], identifier="claim", deleted_at=STAMP)
    trace = runtime.derivation_detail(ctx, summary)["derivation"]
    assert trace["sources"] == [
        {"reference": first, "state": "deleted"},
        {"reference": second, "state": "stale"},
    ]
    assert trace["review"] == expected["review"]


def test_derivation_detail_hides_out_of_scope_sources_and_reports_revoked_id_grant(app_client):
    from dataclasses import replace

    from hotmem.policy import CallerContext, CallerCredential, ShareApproval

    summary, expected = create_summary(app_client)
    runtime = app_client.app.state.runtime
    first, second = expected["sources"]
    with runtime._write_slot() as db:
        db._conn.execute(
            "UPDATE memories SET namespace = 'private' WHERE id = ?", (first["memory_id"],)
        )
        db._conn.execute(
            "UPDATE memories SET created_at = ?, ttl_seconds = 1 WHERE id = ?",
            ("2000-01-01T00:00:00Z", second["memory_id"]),
        )
        db.commit()
    credential = CallerCredential.from_token(
        token="lineage-test",
        caller_id="reader",
        store_id=runtime.store_id,
        namespaces=("",),
        operations=("read",),
    )
    ctx = CallerContext(True, True, "reader", runtime.store_id, credential=credential)
    trace = runtime.derivation_detail(ctx, summary)["derivation"]["sources"]
    assert trace == [
        {"reference": first, "state": "unresolved"},
        {"reference": second, "state": "missing"},
    ]
    grant = ShareApproval(
        "revoked-source",
        "private",
        memory_ids=(first["memory_id"],),
        audience=("reader",),
        revoked=True,
    )
    revoked_ctx = replace(ctx, credential=replace(credential, share_approvals=(grant,)))
    assert runtime.derivation_detail(revoked_ctx, summary)["derivation"]["sources"][0] == {
        "reference": first,
        "state": "revoked",
    }

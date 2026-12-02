import pytest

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


def _portable_formats():
    from hotmem.interchange.hydrate import hydrate_package
    from hotmem.interchange.package import write_package
    from hotmem.snapshot.reader import hydrate_v2
    from hotmem.snapshot.writer import write_snapshot_v2
    from hotmem.swap import hydrate, snapshot

    return [
        ("v2", write_snapshot_v2, hydrate_v2),
        ("interchange", write_package, hydrate_package),
        ("swap.jsonl", snapshot, hydrate),
        ("swap.jsonl.gz", snapshot, hydrate),
    ]


@pytest.mark.parametrize(("name", "write", "restore"), _portable_formats())
def test_derivation_scoped_portability(app_client, tmp_path, name, write, restore):
    from contextlib import closing

    from hotmem.runtime import HotMemRuntime

    summary, envelope = create_summary(app_client)
    runtime = app_client.app.state.runtime
    path = tmp_path / name
    with runtime._read_db() as db:
        write(db, path, row_filter=lambda row: row["id"] == summary)
    with closing(HotMemRuntime(db_path=tmp_path / "restored.sqlite").open()) as target:
        with target._write_slot() as db:
            assert restore(db, path).loaded == 1
            assert restore(db, path).loaded == 0
            assert db.count() == 1
        detail = target.derivation_detail(target.resolve_caller(), summary)["derivation"]
        assert detail == {
            **envelope,
            "sources": [
                {"reference": source, "state": "unresolved"} for source in envelope["sources"]
            ],
        }


def test_http_derivation_scoped_export_and_restore(tmp_path):
    from fastapi.testclient import TestClient

    from hotmem.policy import CallerCredential, PolicyConfig
    from hotmem.server import create_app

    store = "store-lineage"
    credential = CallerCredential.from_token(
        token="lineage-test",
        caller_id="producer",
        store_id=store,
        namespaces=("sources", "summaries"),
        operations=("read", "write", "export", "hydrate"),
    )
    policy = PolicyConfig(store_id=store, require_auth=True, credentials=[credential])
    headers = {
        "Authorization": "Bearer lineage-test",
        "X-HotMem-Store-Id": store,
        "X-HotMem-Session-Id": "lineage-fixture",
    }
    source_headers = {**headers, "X-HotMem-Namespace": "sources"}
    summary_headers = {**headers, "X-HotMem-Namespace": "summaries"}
    path = str(tmp_path / "scoped-snapshot")
    with TestClient(
        create_app(db_path=tmp_path / "source.sqlite", base_dir=tmp_path, policy=policy)
    ) as client:
        records = [
            client.post(
                "/v1/add",
                headers=source_headers,
                json={"identifier": name, "fact": f"Source content for {name}"},
            )
            .raise_for_status()
            .json()
            for name in ("source-a", "source-b")
        ]
        envelope = {
            "sources": [
                {"memory_id": row["memory_id"], "content_hash": row["content_hash"]}
                for row in records
            ],
            "operation": "summarize",
            "recorded_at": STAMP,
            "review": {"reference": "review/7", "status": "reported"},
        }
        summary = (
            client.post(
                "/v1/add",
                headers=summary_headers,
                json={
                    "identifier": "summary",
                    "fact": "Derived",
                    "metadata": {DERIVATION_KEY: envelope},
                },
            )
            .raise_for_status()
            .json()["memory_id"]
        )
        route = f"/v1/memory/{summary}/lineage"
        detail = client.get(route, headers=headers).raise_for_status().json()
        assert detail["derivation"] == {
            **envelope,
            "sources": [
                {"reference": source, "state": "resolved"} for source in envelope["sources"]
            ],
        }
        assert client.get(route, headers=source_headers).status_code == 404
        assert client.get(route, headers=headers, params={"limit": 65}).status_code == 400
        snapshot = (
            client.post(
                "/v1/snapshot",
                headers=summary_headers,
                json={"path": path},
            )
            .raise_for_status()
            .json()
        )
        assert snapshot["exported"] == 1

    with TestClient(
        create_app(db_path=tmp_path / "target.sqlite", base_dir=tmp_path, policy=policy)
    ) as client:
        assert (
            client.post(
                "/v1/hydrate",
                headers=summary_headers,
                json={"path": path},
            )
            .raise_for_status()
            .json()["loaded"]
            == 1
        )
        detail = client.get(route, headers=headers).raise_for_status().json()
        assert detail["derivation"] == {
            **envelope,
            "sources": [
                {"reference": source, "state": "unresolved"} for source in envelope["sources"]
            ],
        }


def test_sqlite_import_rejects_dedup_that_loses_derivation(app_client, tmp_path):
    from contextlib import closing

    from hotmem.db import MemoryDB

    summary, _ = create_summary(app_client)
    source = app_client.mount_dir / "hotmem.sqlite"
    with closing(MemoryDB(tmp_path / "restored.sqlite")) as db:
        assert db.import_sqlite(source) == (4, 0)
        assert db.import_sqlite(source) == (0, 4)
        db._conn.execute("UPDATE memories SET metadata_json = '{}' WHERE id = ?", (summary,))
        db.commit()
        with pytest.raises(ValueError, match="different derivation"):
            db.import_sqlite(source)
        assert db.get_memory(summary)["metadata_json"] == "{}"
        assert db.count() == 4


def test_malformed_derivation_rolls_back_swap(app_client, tmp_path, monkeypatch):
    import json
    from contextlib import closing

    import hotmem.swap as swap
    from hotmem.db import MemoryDB

    summary, _ = create_summary(app_client)
    path = tmp_path / "restore.jsonl"
    runtime = app_client.app.state.runtime
    with runtime._read_db() as db:
        swap.snapshot(db, path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    derived = next(row for row in rows if row["id"] == summary)
    metadata = json.loads(derived["metadata_json"])
    metadata[DERIVATION_KEY]["sources"] = []
    derived["metadata_json"] = json.dumps(metadata)
    ordered = [row for row in rows if row["id"] != summary] + [derived]
    path.write_text("".join(json.dumps(row) + "\n" for row in ordered))
    monkeypatch.setattr(swap, "HYDRATE_BATCH", 1)
    with closing(MemoryDB(tmp_path / "restored.sqlite")) as db:
        with pytest.raises(ValueError, match="derivation.sources"):
            swap.hydrate(db, path)
        assert db.count() == 0

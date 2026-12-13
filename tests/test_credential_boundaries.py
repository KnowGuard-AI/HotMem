import json

from fastapi.testclient import TestClient

from hotmem.policy import CallerCredential, PolicyConfig
from hotmem.server import create_app


def test_validation_errors_do_not_echo_credentials(tmp_path):
    key = "np" + "m_" + "x" * 36
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        response = client.post("/v1/search", json={"query": "q", "top_k": key})
    assert response.status_code == 422
    assert key not in response.text
    assert response.json()["detail"][0]["loc"] == ["body", "top_k"]


def test_metadata_keys_and_write_traces_do_not_disclose_credentials(tmp_path, hotmem_logs):
    key = "np" + "m_" + "x" * 36
    credential = CallerCredential.from_token(
        token="test",
        caller_id="tester",
        store_id="test-store",
        namespaces=("team",),
        operations=("read", "write"),
        secret_action="redact",
    )
    app = create_app(
        db_path=tmp_path / "test.db",
        policy=PolicyConfig(store_id="test-store", require_auth=True, credentials=[credential]),
    )
    headers = {
        "Authorization": "Bearer test",
        "X-HotMem-Store-Id": "test-store",
        "X-HotMem-Namespace": "team",
        "X-HotMem-Session-Id": "test-session",
    }
    with TestClient(app) as client:
        memory_id = (
            client.post(
                "/v1/add",
                headers=headers,
                json={"identifier": key, "fact": "visible", "metadata": {"nested": {key: "drop"}}},
            )
            .raise_for_status()
            .json()["memory_id"]
        )
        data = client.get(f"/v1/memory/{memory_id}", headers=headers).raise_for_status().json()
    assert data["metadata"] == {"nested": {}}
    assert key not in json.dumps(data)
    assert key not in hotmem_logs.text


def test_restricted_snapshot_never_copies_raw_attachments_or_tombstone_credentials(tmp_path):
    key = "np" + "m_" + "x" * 36
    backing = tmp_path / "backing.txt"
    backing.write_text(key)
    credential = CallerCredential.from_token(
        token="test",
        caller_id="tester",
        store_id="test-store",
        namespaces=("team",),
        operations=("read", "write", "export"),
        secret_action="redact",
        allow_attachments=True,
    )
    app = create_app(
        db_path=tmp_path / "test.db",
        base_dir=tmp_path,
        policy=PolicyConfig(store_id="test-store", require_auth=True, credentials=[credential]),
    )
    headers = {
        "Authorization": "Bearer test",
        "X-HotMem-Store-Id": "test-store",
        "X-HotMem-Namespace": "team",
        "X-HotMem-Session-Id": "test-session",
    }
    with TestClient(app) as client:
        client.post(
            "/v1/add",
            headers=headers,
            json={
                "identifier": "reference",
                "file_uri": backing.name,
                "byte_offset": 0,
                "byte_length": len(key),
                "summary": "file reference",
            },
        ).raise_for_status()
        deleted = client.post("/v1/add", headers=headers, json={"identifier": key, "fact": "old"})
        memory_id = deleted.raise_for_status().json()["memory_id"]
        client.delete(f"/v1/memory/{memory_id}", headers=headers).raise_for_status()
        denied = tmp_path / "denied"
        response = client.post(
            "/v1/snapshot",
            headers=headers,
            json={
                "path": str(denied),
                "copy_attachments": True,
            },
        )
        assert response.status_code == 403
        assert response.json()["error"] == "attachment_disclosure_required"
        assert not denied.exists()
        artifact = tmp_path / "verified"
        client.post(
            "/v1/snapshot", headers=headers, json={"path": str(artifact)}
        ).raise_for_status()
    contents = b"\n".join(path.read_bytes() for path in artifact.rglob("*") if path.is_file())
    assert memory_id.encode() in contents
    assert key.encode() not in contents

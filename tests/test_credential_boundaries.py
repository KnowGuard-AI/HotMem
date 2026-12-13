import json

from fastapi.testclient import TestClient

from hotmem.policy import CallerCredential, PolicyConfig
from hotmem.server import create_app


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

import json
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from hotmem.policy import CallerCredential, PolicyConfig
from hotmem.server import create_app


def test_daemon_mirror(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "store.db")) as client:
        headers = {"X-HotMem-Namespace": "herofactory/demo"}
        ids = [
            client.post(
                "/v1/add",
                headers=headers,
                json={
                    "identifier": name,
                    "fact": f"Character {name}",
                    "source": "app-a",
                    "memory_type": "character",
                },
            ).json()["memory_id"]
            for name in ("Ada", "Bert", "Cleo")
        ]
        client.post(
            "/v1/add",
            headers={"X-HotMem-Namespace": "other"},
            json={"identifier": "other", "fact": "Character decoy"},
        ).raise_for_status()
        params = {"namespace": "herofactory/demo", "source": "app-a", "memory_type": "character"}

        def listed():
            return {
                row["id"]
                for row in client.get("/v1/memories", params=params)
                .raise_for_status()
                .json()["memories"]
            }

        assert listed() == set(ids)
        rows = client.get("/v1/memories", params=params).raise_for_status().json()["memories"]
        assert {row["namespace"] for row in rows} == {"herofactory/demo"}
        page = client.get("/v1/memories", params={**params, "limit": 1}).raise_for_status().json()
        assert len(page["memories"]) == 1
        rest = (
            client.get("/v1/memories", params={**params, "cursor": page["next_cursor"]})
            .raise_for_status()
            .json()
        )
        assert {row["id"] for row in page["memories"] + rest["memories"]} == set(ids)
        assert client.delete(f"/v1/memory/{ids[0]}").json() == {
            "deleted": True,
            "memory_id": ids[0],
        }
        assert listed() == set(ids[1:])
        hits = client.post(
            "/v1/search",
            headers=headers,
            json={"query": "Character Ada", "namespace": "herofactory/demo"},
        ).json()["memories"]
        assert {hit["memory_id"] for hit in hits} == set(ids[1:])
        assert all(hit["memory_type"] == "character" for hit in hits)
        target = tmp_path / "snapshot"
        client.post("/v1/snapshot", json={"path": str(target)}).raise_for_status()
        tombstone = json.loads((target / "tombstones.jsonl").read_text())
        assert tombstone["memory_id"] == ids[0]
        assert client.delete(f"/v1/memory/{ids[0]}").status_code == 404
    with TestClient(create_app(db_path=tmp_path / "restored.db")) as restored:
        restored.post("/v1/hydrate", json={"path": str(target)}).raise_for_status()
        assert restored.get(f"/v1/memory/{ids[0]}").status_code == 404
        restored_target = tmp_path / "restored-snapshot"
        restored.post("/v1/snapshot", json={"path": str(restored_target)}).raise_for_status()
        assert json.loads((restored_target / "tombstones.jsonl").read_text()) == tombstone
        for memory_id in ids[1:]:
            row = restored.get(f"/v1/memory/{memory_id}").raise_for_status().json()
            assert row["memory_type"] == "character"


def test_daemon_delete_denies_other_namespace(tmp_path):
    namespace = "herofactory/demo"
    policy = PolicyConfig(
        store_id="mirror",
        require_auth=True,
        credentials=[
            CallerCredential.from_token(
                token=token, caller_id=token, store_id="mirror", namespaces=(scope,)
            )
            for token, scope in (("app-a", namespace), ("app-b", "other"))
        ],
    )
    auth = {
        "Authorization": "Bearer app-a",
        "X-HotMem-Store-Id": "mirror",
        "X-HotMem-Session-Id": "mirror-session",
        "X-HotMem-Namespace": namespace,
    }
    outsider = {**auth, "Authorization": "Bearer app-b", "X-HotMem-Namespace": "other"}
    with TestClient(create_app(db_path=tmp_path / "policy.db", policy=policy)) as client:
        added = (
            client.post(
                "/v1/add",
                headers=auth,
                json={"identifier": "Ada", "fact": "Character Ada", "memory_type": "character"},
            )
            .raise_for_status()
            .json()
        )
        path = f"/v1/memory/{added['memory_id']}"
        assert client.delete(path, headers=outsider).status_code == 403
        assert (
            client.get(path, headers=auth).raise_for_status().json()["memory_type"] == "character"
        )


def test_daemon_deletion_replays_on_seeded_replica(tmp_path):
    from hotmem.db import MemoryDB
    from hotmem.events import replay_with_cursor

    app = create_app(db_path=tmp_path / "source.db")
    replica = MemoryDB(tmp_path / "replica.db")
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/add",
                json={"identifier": "Ada", "fact": "Character Ada", "memory_type": "character"},
            )
            memory_id = response.raise_for_status().json()["memory_id"]
            source = app.state.runtime.db
            seeded = replay_with_cursor(source, replica)
            assert replica.get_memory(memory_id)["memory_type"] == "character"

            client.delete(
                f"/v1/memory/{memory_id}", params={"reason": "retired"}
            ).raise_for_status()
            replay_with_cursor(source, replica, cursor=seeded.cursor)
            assert replica.get_memory(memory_id) is None
            assert replica.get_tombstone(memory_id)["reason"] == "retired"
    finally:
        replica.close()


def test_delete_rolls_back_if_tombstone_write_fails(tmp_path, monkeypatch):
    from hotmem.db import MemoryDB

    def fail(*args, **kwargs):
        raise RuntimeError("injected tombstone failure")

    app = create_app(db_path=tmp_path / "rollback.db")
    with TestClient(app, raise_server_exceptions=False) as client:
        memory_id = (
            client.post("/v1/add", json={"identifier": "Ada", "fact": "Character Ada"})
            .raise_for_status()
            .json()["memory_id"]
        )
        path = f"/v1/memory/{memory_id}"
        with monkeypatch.context() as patch:
            patch.setattr(MemoryDB, "record_tombstone", fail)
            assert client.delete(path).status_code == 500
        assert client.get(path).status_code == 200
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(client.delete, (path, path)))
        assert sorted(response.status_code for response in responses) == [200, 404]

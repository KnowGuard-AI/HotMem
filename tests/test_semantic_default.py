"""Potion-base-8M (model2vec) as the default HotMem embedder (#158).

Focused checks, one section per work package:

- WP1: model2vec is a standard install requirement, pinned exactly.
- WP2: the implicit default never reinterprets or mixes a store's existing
  vectors; an explicit selection is warned about, and `hotmem reembed` is the
  one explicit conversion path.

The ``default_env`` fixture isolates every check from the developer's real
environment: no embedder override, a private models directory, a stub
model2vec (no real weights are loaded), and a download trap.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import random
import sys
import tomllib
import types
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from hotmem.cli import main
from hotmem.db import MemoryDB
from hotmem.embed import (
    EMBEDDING_MODEL,
    EmbeddingDescriptor,
    HashEmbedder,
    resolve_embedder_from_config,
)
from hotmem.reembed import (
    EmbeddingSpaceMismatchError,
    check_default_embedding_space,
    foreign_embedding_spaces,
    read_embedding_spaces,
)
from hotmem.runtime import HotMemRuntime
from hotmem.swap import add_memory

ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_KEY = "local-m2v/potion-base-8M/rev:v1/norm:l2/pp:m2v-static-v1"
_STUB_DIM = 256


# ── isolation helpers ───────────────────────────────────────────────────────


def _stub_vec(text: str) -> list[float]:
    rng = random.Random(hashlib.md5(text.encode(), usedforsecurity=False).hexdigest())
    return [rng.uniform(-1.0, 1.0) for _ in range(_STUB_DIM)]


class _StubStaticModel:
    """Deterministic stand-in for model2vec.StaticModel; loads only local paths."""

    loads: list[str] = []

    def __init__(self, path: str) -> None:
        self.dim = _STUB_DIM
        self.path = path

    @staticmethod
    def from_pretrained(path: str) -> _StubStaticModel:
        assert Path(path).is_dir(), f"must load a local artifact, never a hub name: {path}"
        _StubStaticModel.loads.append(path)
        return _StubStaticModel(path)

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [_stub_vec(text) for text in texts]


class _OtherSpace:
    """A third embedding space, foreign to both hash and potion-base-8M."""

    descriptor = EmbeddingDescriptor(
        implementation="local-m2v", model="other-model", dimension=8, revision="r9"
    )

    def embed(self, text: str) -> list[float]:
        rng = random.Random(text)
        return [rng.uniform(-1.0, 1.0) for _ in range(8)]


def _no_download(*_args, **_kwargs):
    pytest.fail("the default embedder must never download a model")


@pytest.fixture
def default_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """No embedder override, private models dir, stub model2vec, download trap."""
    monkeypatch.delenv("HOTMEM_EMBEDDER", raising=False)
    monkeypatch.delenv("HOTMEM_EMBEDDER_MODEL_PATH", raising=False)
    models = tmp_path / "models"
    monkeypatch.setenv("HOTMEM_MODELS_DIR", str(models))
    monkeypatch.setitem(
        sys.modules, "model2vec", types.SimpleNamespace(StaticModel=_StubStaticModel)
    )
    monkeypatch.setattr("hotmem.models._hub_downloader", _no_download)
    monkeypatch.setattr("hotmem.models.fetch_model", _no_download)
    saved_semantic = sys.modules.pop("hotmem.semantic", None)
    _StubStaticModel.loads = []

    def provision() -> Path:
        """Install a verified stand-in for the pinned potion-base-8M artifact."""
        from hotmem.models import DEFAULT_MODEL, KNOWN_MODELS, PIN_NAME

        real = KNOWN_MODELS[DEFAULT_MODEL]
        artifact = models / DEFAULT_MODEL
        artifact.mkdir(parents=True)
        checksums = {}
        for name in real.files:
            content = f"stub {name}".encode()
            (artifact / name).write_bytes(content)
            checksums[name] = hashlib.sha256(content).hexdigest()
        # Same pin (so the real descriptor key), checksums of the stand-in bytes.
        monkeypatch.setitem(KNOWN_MODELS, DEFAULT_MODEL, replace(real, files=checksums))
        (artifact / PIN_NAME).write_text(json.dumps(real.pin, sort_keys=True), encoding="utf-8")
        return artifact

    yield types.SimpleNamespace(models=models, provision=provision)
    sys.modules.pop("hotmem.semantic", None)
    if saved_semantic is not None:
        sys.modules["hotmem.semantic"] = saved_semantic


def _flag_for(embedder) -> str:
    return "hash" if embedder.descriptor.key == EMBEDDING_MODEL else "local-semantic"


def _foreign_to(embedder):
    """An embedder whose space differs from ``embedder``'s."""
    return _OtherSpace() if embedder.descriptor.key == EMBEDDING_MODEL else HashEmbedder()


def _store(path: Path, embedder, facts: tuple[str, ...] = ("alpha fact", "beta fact")) -> Path:
    db = MemoryDB(path)
    try:
        for i, fact in enumerate(facts):
            add_memory(db, f"id-{i}", fact, embedder=embedder)
    finally:
        db.close()
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical_rows(path: Path) -> list[tuple]:
    db = MemoryDB(path, read_only=True)
    try:
        return sorted(
            (r["id"], r["identifier"], r["fact_text"], r["content_hash"], r["created_at"])
            for r in db.all_rows()
        )
    finally:
        db.close()


# ── WP1: standard dependency ────────────────────────────────────────────────


def test_model2vec_is_an_exact_standard_requirement():
    """model2vec==0.10.0 moved out of the optional extra into core deps."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert "model2vec==0.10.0" in project["dependencies"]
    extras = project["optional-dependencies"]
    # The extra stays as an empty alias so existing install commands work.
    assert extras["semantic"] == []
    assert not any("model2vec" in dep for deps in extras.values() for dep in deps)


def test_installed_distribution_requires_model2vec_unconditionally():
    requirements = importlib.metadata.requires("hotmem") or []
    model2vec = [req for req in requirements if req.startswith("model2vec")]
    assert model2vec == ["model2vec==0.10.0"]  # no `extra == ...` marker
    assert importlib.metadata.version("model2vec") == "0.10.0"


def test_lockfile_records_model2vec_as_a_core_dependency():
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    hotmem = next(pkg for pkg in lock["package"] if pkg["name"] == "hotmem")
    assert {"name": "model2vec"} in hotmem["dependencies"]
    assert "semantic" not in hotmem.get("optional-dependencies", {})
    pinned = [d for d in hotmem["metadata"]["requires-dist"] if d["name"] == "model2vec"]
    assert pinned == [{"name": "model2vec", "specifier": "==0.10.0"}]
    locked = next(pkg for pkg in lock["package"] if pkg["name"] == "model2vec")
    assert locked["version"] == "0.10.0"


# ── WP2: no silent mixing; explicit re-embedding ────────────────────────────


def test_guard_names_foreign_spaces_and_both_explicit_choices():
    counts = {EMBEDDING_MODEL: 3, SEMANTIC_KEY: 2}
    assert foreign_embedding_spaces(counts, SEMANTIC_KEY) == {EMBEDDING_MODEL: 3}

    class _Semantic:
        descriptor = types.SimpleNamespace(key=SEMANTIC_KEY)

    with pytest.raises(EmbeddingSpaceMismatchError) as err:
        check_default_embedding_space(counts, _Semantic(), store="/s.sqlite")
    message = str(err.value)
    assert f"{EMBEDDING_MODEL} (3)" in message
    assert "left unchanged" in message
    assert "hotmem reembed --db /s.sqlite" in message
    assert "--embedder hash" in message


def test_guard_accepts_empty_and_same_space_stores():
    embedder = HashEmbedder()
    check_default_embedding_space({}, embedder, store="s")
    check_default_embedding_space({EMBEDDING_MODEL: 5}, embedder, store="s")


def test_reading_vector_spaces_never_creates_or_changes_a_store(tmp_path: Path):
    missing = tmp_path / "missing.sqlite"
    assert read_embedding_spaces(missing) == {}
    assert not missing.exists()

    store = _store(tmp_path / "hash.sqlite", HashEmbedder())
    before = _digest(store)
    assert read_embedding_spaces(store) == {EMBEDDING_MODEL: 2}
    assert _digest(store) == before


def test_default_runtime_refuses_foreign_store_and_leaves_it_unchanged(default_env, tmp_path: Path):
    default_env.provision()
    default = resolve_embedder_from_config(None)
    store = _store(tmp_path / "foreign.sqlite", _foreign_to(default))
    before = (_digest(store), _canonical_rows(store))

    with pytest.raises(EmbeddingSpaceMismatchError, match="hotmem reembed"):
        HotMemRuntime(db_path=store).open()
    assert (_digest(store), _canonical_rows(store)) == before

    # The refusal released the store lock; an explicit choice opens it.
    runtime = HotMemRuntime(db_path=store, embedder=_foreign_to(default)).open()
    runtime.close()


def test_explicit_embedder_opens_a_store_with_other_spaces(tmp_path: Path):
    store = _store(tmp_path / "mixed.sqlite", _OtherSpace())
    runtime = HotMemRuntime(db_path=store, embedder=HashEmbedder()).open()
    try:
        assert runtime.db.embedding_model_counts() == {_OtherSpace.descriptor.key: 2}
    finally:
        runtime.close()


@pytest.mark.parametrize("command", ["search", "add"])
def test_cli_default_refuses_foreign_store(default_env, tmp_path: Path, command: str):
    default_env.provision()
    default = resolve_embedder_from_config(None)
    store = _store(tmp_path / "foreign.sqlite", _foreign_to(default))
    before = (_digest(store), _canonical_rows(store))
    args = (
        ["search", "alpha", "--db", str(store)]
        if command == "search"
        else ["add", "id-new", "new fact", "--db", str(store)]
    )
    result = CliRunner().invoke(main, args)
    assert result.exit_code != 0
    assert "hotmem reembed --db" in result.output
    assert "left unchanged" in result.output
    assert (_digest(store), _canonical_rows(store)) == before


def test_cli_explicit_selection_proceeds_with_a_visible_warning(default_env, tmp_path: Path):
    default_env.provision()
    default = resolve_embedder_from_config(None)
    store = _store(tmp_path / "foreign.sqlite", _foreign_to(default))
    result = CliRunner().invoke(
        main, ["search", "alpha fact", "--db", str(store), "--embedder", _flag_for(default)]
    )
    assert result.exit_code == 0, result.output
    assert "outside the selected embedder's space" in result.output
    assert "alpha fact" in result.output  # lexical match still returned


def test_reembed_is_the_explicit_conversion_path(default_env, tmp_path: Path):
    """`hotmem reembed --db` converts to the default space; text and ids are kept."""
    default_env.provision()
    default = resolve_embedder_from_config(None)
    store = _store(tmp_path / "foreign.sqlite", _foreign_to(default))
    rows = _canonical_rows(store)

    dry = CliRunner().invoke(main, ["reembed", "--db", str(store), "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert read_embedding_spaces(store) == {_foreign_to(default).descriptor.key: 2}

    done = CliRunner().invoke(main, ["reembed", "--db", str(store)])
    assert done.exit_code == 0, done.output
    assert read_embedding_spaces(store) == {default.descriptor.key: 2}
    assert _canonical_rows(store) == rows

    # Once converted, the implicit default opens the store normally.
    HotMemRuntime(db_path=store).open().close()


def test_default_mcp_read_only_refuses_foreign_store(default_env, tmp_path: Path):
    pytest.importorskip("mcp", reason="requires the optional [mcp] extra")
    from hotmem.mcp_server import run

    default_env.provision()
    default = resolve_embedder_from_config(None)
    store = _store(tmp_path / "foreign.sqlite", _foreign_to(default))
    with pytest.raises(EmbeddingSpaceMismatchError):
        asyncio.run(run(store, read_only=True))


def test_default_playground_backend_refuses_foreign_store(default_env, tmp_path: Path):
    from hotmem.playground import _DirectBackend

    default_env.provision()
    default = resolve_embedder_from_config(None)
    store = _store(tmp_path / "foreign.sqlite", _foreign_to(default))
    before = _digest(store)
    with pytest.raises(EmbeddingSpaceMismatchError):
        _DirectBackend(str(store))
    assert _digest(store) == before

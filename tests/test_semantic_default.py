"""Potion-base-8M (model2vec) as the default HotMem embedder (#158).

Focused checks, one section per work package:

- WP1: model2vec is a standard install requirement, pinned exactly.
"""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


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

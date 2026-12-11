"""--mount and --db together on serve and mcp.

v0.2.7 refused ``serve --mount DIR --db PATH`` outright, even when PATH was
the mount's own database (a common result of a global ``HOTMEM_DB``). The
redundant pair is now accepted and the mount wins; a conflicting pair is
refused with a message naming where each value came from.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from hotmem.cli import main


@pytest.fixture
def captured_serve(monkeypatch):
    """Run `serve` up to the point it would bind, recording the store it chose."""
    import uvicorn

    import hotmem.server

    seen: dict = {}

    from types import SimpleNamespace

    def fake_create_app(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(store_id="t")))

    monkeypatch.setattr(hotmem.server, "create_app", fake_create_app)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    return seen


def _serve(*args, env=None):
    return CliRunner().invoke(
        main, ["serve", "--embedder", "hash", *args], env=env or {}, catch_exceptions=False
    )


def test_serve_accepts_db_naming_the_mount_database(tmp_path: Path, captured_serve):
    mount = tmp_path / "brain"
    result = _serve("--mount", str(mount), "--db", str(mount / "hotmem.sqlite"))
    assert result.exit_code == 0, result.output
    assert Path(captured_serve["db_path"]) == (mount / "hotmem.sqlite").resolve()
    assert captured_serve["swap_path"] is not None  # the mount, not a bare db, was served


def test_serve_accepts_matching_db_from_environment(tmp_path: Path, captured_serve):
    mount = tmp_path / "brain"
    result = _serve("--mount", str(mount), env={"HOTMEM_DB": str(mount / "hotmem.sqlite")})
    assert result.exit_code == 0, result.output
    assert Path(captured_serve["db_path"]) == (mount / "hotmem.sqlite").resolve()


def test_serve_refuses_a_different_db_and_names_both_sources(tmp_path: Path, captured_serve):
    mount = tmp_path / "brain"
    other = tmp_path / "other.sqlite"
    result = _serve("--mount", str(mount), "--db", str(other))
    assert result.exit_code != 0
    assert "--mount" in result.output and "--db" in result.output
    assert str(other) in result.output
    assert "Drop --db" in result.output
    assert not captured_serve  # nothing was served
    assert not mount.exists()  # and the mount was not bootstrapped


def test_serve_conflict_names_the_environment_variable(tmp_path: Path, captured_serve):
    result = _serve(
        "--mount", str(tmp_path / "brain"), env={"HOTMEM_DB": str(tmp_path / "other.sqlite")}
    )
    assert result.exit_code != 0
    assert "HOTMEM_DB (environment)" in result.output


def test_mcp_refuses_a_conflicting_db_before_importing_mcp(tmp_path: Path):
    result = CliRunner().invoke(
        main,
        ["mcp", "--mount", str(tmp_path / "brain"), "--db", str(tmp_path / "other.sqlite")],
    )
    assert result.exit_code != 0
    assert "names a different store" in result.output


def test_serve_still_requires_an_explicit_store():
    result = CliRunner().invoke(main, ["serve"], env={})
    assert result.exit_code != 0
    assert "requires an explicit store" in result.output


def test_serve_accepts_db_through_a_symlinked_database(tmp_path: Path, captured_serve):
    mount = tmp_path / "brain"
    mount.mkdir()
    real = tmp_path / "elsewhere.sqlite"
    real.touch()
    (mount / "hotmem.sqlite").symlink_to(real)
    result = _serve("--mount", str(mount), "--db", str(mount / "hotmem.sqlite"))
    assert result.exit_code == 0, result.output


def test_unexpanded_tilde_mount_is_not_treated_as_home(tmp_path: Path, captured_serve, monkeypatch):
    """serve resolves ~ literally (relative to cwd), so reconcile must too."""
    monkeypatch.chdir(tmp_path)
    home_db = Path("~/brain/hotmem.sqlite").expanduser()
    result = _serve(env={"HOTMEM_MOUNT": "~/brain", "HOTMEM_DB": str(home_db)})
    assert result.exit_code != 0
    assert "names a different store" in result.output
    assert not captured_serve


def test_mcp_missing_target_message_is_intact():
    result = CliRunner().invoke(main, ["mcp"], env={})
    assert "explicit target: pass --url" in result.output

"""MCP isolation must never leave the user's setup broken.

The mechanism is global state with no per-invocation flag, so a crashed run could
leave servers disabled unless stashed configs are restored safely and idempotently.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lab.engine import mcp_isolation


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "mcp_config.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "slack": {"command": "npx", "args": ["slack"]},
                    "github": {"command": "npx", "args": ["gh"]},
                    "notion": {"command": "npx", "args": ["notion"]},
                    "superstate": {"command": "superstate", "args": ["mcp"]},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp_isolation, "MCP_CONFIG", path)
    monkeypatch.setattr(mcp_isolation, "STASH", path.with_suffix(".json.blyte-eval-stash"))
    return path


def _servers(path: Path) -> set[str]:
    return set(json.loads(path.read_text())["mcpServers"])


def test_strips_all_servers_by_default(cfg: Path) -> None:
    assert mcp_isolation.KEEP_BY_DEFAULT == frozenset()
    with mcp_isolation.stripped_mcp_servers() as stripped:
        assert _servers(cfg) == set()
        assert stripped == ["github", "notion", "slack", "superstate"]
    assert _servers(cfg) == {"slack", "github", "notion", "superstate"}


def test_restores_even_when_the_run_raises(cfg: Path) -> None:
    with pytest.raises(RuntimeError):
        with mcp_isolation.stripped_mcp_servers():
            assert _servers(cfg) == set()
            raise RuntimeError("run exploded")
    assert _servers(cfg) == {"slack", "github", "notion", "superstate"}


def test_self_heals_from_a_previous_run_that_died(cfg: Path) -> None:
    """The case a try/finally cannot cover: the process was killed outright."""
    original = cfg.read_text()
    mcp_isolation.STASH.write_text(original, encoding="utf-8")
    cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

    with mcp_isolation.stripped_mcp_servers():
        pass

    assert _servers(cfg) == {"slack", "github", "notion", "superstate"}
    assert not mcp_isolation.STASH.exists()


def test_self_heals_legacy_superstate_eval_stash(cfg: Path) -> None:
    """Old `.json.superstate-eval-stash` files left behind are still recovered."""
    original = cfg.read_text()
    legacy_stash = cfg.with_suffix(".json.superstate-eval-stash")
    legacy_stash.write_text(original, encoding="utf-8")
    cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

    with mcp_isolation.stripped_mcp_servers():
        pass

    assert _servers(cfg) == {"slack", "github", "notion", "superstate"}
    assert not legacy_stash.exists()


def test_disabled_is_a_no_op(cfg: Path) -> None:
    with mcp_isolation.stripped_mcp_servers(enabled=False) as stripped:
        assert stripped == []
        assert _servers(cfg) == {"slack", "github", "notion", "superstate"}


def test_missing_config_does_not_break_a_run(cfg: Path) -> None:
    cfg.unlink()
    with mcp_isolation.stripped_mcp_servers() as stripped:
        assert stripped == []


def test_the_original_is_moved_not_copied(cfg: Path) -> None:
    """The config holds live credentials; a copy would put a second copy of them on disk."""
    inode_before = cfg.stat().st_ino
    with mcp_isolation.stripped_mcp_servers():
        assert mcp_isolation.STASH.stat().st_ino == inode_before
    assert cfg.stat().st_ino == inode_before


def test_servers_to_keep_is_empty(cfg: Path) -> None:
    assert mcp_isolation.servers_to_keep(harness_mode=True) == frozenset()
    assert mcp_isolation.servers_to_keep(harness_mode=False) == frozenset()
    with mcp_isolation.stripped_mcp_servers(keep=mcp_isolation.servers_to_keep(True)) as stripped:
        assert _servers(cfg) == set()
        assert stripped == ["github", "notion", "slack", "superstate"]
    assert _servers(cfg) == {"slack", "github", "notion", "superstate"}

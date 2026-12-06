"""Strip unrelated MCP servers for the duration of an evaluation run.

WHY
---
Every `agy` invocation loads the schemas of every globally-enabled MCP server before it reads
a single line of the task. Benchmark tasks do not use external MCP servers such as `github`,
`notion`, or `slack`, so loading them adds ambient prompt overhead and latency.

WHY IT IS DONE HERE RATHER THAN BY HAND
---------------------------------------
`agy` has no per-invocation flag for this, so isolation operates on the user config file:

* **The original is renamed, never copied.** That file holds live API credentials. Copying it
  would put a second copy of those secrets somewhere; renaming moves the same inode and
  preserves its permissions exactly.
* **It self-heals on entry.** If a previous run died before restoring, the stashed original is
  still on disk next to the config (including legacy `.json.superstate-eval-stash` files), and
  the next run puts it back before doing anything else.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)

MCP_CONFIG = Path.home() / ".gemini" / "config" / "mcp_config.json"
STASH = MCP_CONFIG.with_suffix(".json.blyte-eval-stash")

KEEP_BY_DEFAULT: frozenset[str] = frozenset()


def servers_to_keep(harness_mode: bool = True) -> frozenset[str]:
    """Servers to keep for a run: none by default."""
    del harness_mode
    return KEEP_BY_DEFAULT


def _legacy_stash_path() -> Path:
    return MCP_CONFIG.with_suffix(".json.superstate-eval-stash")


def _restore(reason: str) -> bool:
    """Put the stashed original back. Idempotent; safe to call when nothing is stashed."""
    candidates = [STASH]
    legacy = _legacy_stash_path()
    if legacy != STASH:
        candidates.append(legacy)

    for stash_path in candidates:
        if not stash_path.exists():
            continue
        try:
            os.replace(stash_path, MCP_CONFIG)
            logger.info("MCP config restored (%s)", reason)
            return True
        except OSError as e:
            logger.error(
                "COULD NOT RESTORE MCP CONFIG: %s. The original is at %s -- "
                "move it back to %s to restore your MCP servers.",
                e,
                stash_path,
                MCP_CONFIG,
            )
            return False
    return False


@contextlib.contextmanager
def stripped_mcp_servers(keep: frozenset[str] = KEEP_BY_DEFAULT, enabled: bool = True) -> Iterator[list[str]]:
    """Remove non-essential MCP servers for the duration of the block.

    Yields the list of server names that were stripped (empty if isolation did not apply).
    Never raises on failure: a run with the servers still loaded is more expensive but still
    valid, and every harness in a run is affected identically, so it is not a confound. It warns
    instead, and the caller records the outcome in provenance.
    """
    if not enabled:
        yield []
        return

    _restore("recovering from an earlier run that did not clean up")

    if not MCP_CONFIG.is_file():
        logger.info("no MCP config at %s; nothing to strip", MCP_CONFIG)
        yield []
        return

    try:
        original = json.loads(MCP_CONFIG.read_text(encoding="utf-8"))
        servers = original.get("mcpServers") or {}
        stripped = sorted(n for n in servers if n not in keep)
        if not stripped:
            yield []
            return
        filtered = dict(original)
        filtered["mcpServers"] = {n: c for n, c in servers.items() if n in keep}

        os.replace(MCP_CONFIG, STASH)
        MCP_CONFIG.write_text(json.dumps(filtered, indent=2), encoding="utf-8")
        MCP_CONFIG.chmod(0o644)
        logger.info(
            "MCP servers stripped for this run: %s (kept: %s).",
            ", ".join(stripped),
            ", ".join(sorted(keep)) or "none",
        )
    except Exception as e:
        logger.warning("could not strip MCP servers (%s); the run continues with them loaded", e)
        _restore("strip failed partway")
        yield []
        return

    try:
        yield stripped
    finally:
        _restore("run finished")

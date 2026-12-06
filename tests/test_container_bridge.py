"""Tests for plain `docker exec` container bridge script generation.

Validates that `./run-in-container` forwards directly to `docker exec -i -w /app`
without shunting through `blyte`, and preserves exit codes and stdin streaming.
"""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys

from lab.engine.drivers.agy_cli import AgyCliDriver


class FakeContainer:
    """Minimal fake container object providing an id and name."""

    def __init__(self, container_id: str = "cnt-test-12345") -> None:
        self.id = container_id
        self.name = f"eval-{container_id}"


def _create_fake_docker(bin_dir: Path) -> Path:
    """Create a mock docker executable simulating docker exec forwarding."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(
        "#!/usr/bin/env bash\n"
        "set -eu\n"
        'if [ "${1:-}" = "exec" ]; then\n'
        "    shift\n"
        '    while [ "$#" -gt 0 ]; do\n'
        '        case "$1" in\n'
        "            -i|-t|-it)\n"
        "                shift\n"
        "                ;;\n"
        "            -w)\n"
        "                shift 2\n"
        "                ;;\n"
        "            *)\n"
        "                shift\n"
        "                break\n"
        "                ;;\n"
        "        esac\n"
        "    done\n"
        "fi\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    current_mode = docker_bin.stat().st_mode
    docker_bin.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return docker_bin


def _create_fake_blyte(bin_dir: Path, log_file: Path) -> Path:
    """Create a mock blyte executable that records any unexpected invocation."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    blyte_bin = bin_dir / "blyte"
    blyte_bin.write_text(
        "#!/usr/bin/env bash\n"
        "set -eu\n"
        f'echo "$@" >> "{log_file}"\n'
        "exit 99\n",
        encoding="utf-8",
    )
    current_mode = blyte_bin.stat().st_mode
    blyte_bin.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return blyte_bin


def test_setup_container_bridge_generates_plain_docker_exec_script(tmp_path: Path) -> None:
    """Ensure _setup_container_bridge emits plain docker exec without blyte shunt."""
    driver = AgyCliDriver(cli_path=sys.executable)
    container = FakeContainer("cnt-plain-42")

    driver._setup_container_bridge(workspace_path=tmp_path, container=container)

    script_path = tmp_path / "run-in-container"
    assert script_path.is_file(), "run-in-container script must be created"

    mode = script_path.stat().st_mode
    assert mode & stat.S_IXUSR
    assert mode & stat.S_IXGRP
    assert mode & stat.S_IXOTH

    content = script_path.read_text(encoding="utf-8")
    assert "set -o pipefail" in content
    assert 'exec docker exec -i -w /app "cnt-plain-42" "$@"' in content
    assert "blyte" not in content
    assert "shunt" not in content


def test_container_bridge_preserves_exit_code(tmp_path: Path) -> None:
    """Ensure non-zero exit codes are preserved through the container bridge."""
    driver = AgyCliDriver(cli_path=sys.executable)
    container = FakeContainer("cnt-exit-99")
    driver._setup_container_bridge(workspace_path=tmp_path, container=container)

    script_path = tmp_path / "run-in-container"
    bin_dir = tmp_path / "bin"
    _create_fake_docker(bin_dir)

    test_env = os.environ.copy()
    test_env["PATH"] = f"{bin_dir}:{test_env.get('PATH', '')}"

    result = subprocess.run(
        [str(script_path), "bash", "-c", "exit 42"],
        env=test_env,
        capture_output=True,
    )
    assert result.returncode == 42


def test_container_bridge_preserves_stdin_piping(tmp_path: Path) -> None:
    """Ensure stdin streaming is faithfully preserved across the container bridge."""
    driver = AgyCliDriver(cli_path=sys.executable)
    container = FakeContainer("cnt-stdin-123")
    driver._setup_container_bridge(workspace_path=tmp_path, container=container)

    script_path = tmp_path / "run-in-container"
    bin_dir = tmp_path / "bin"
    _create_fake_docker(bin_dir)

    test_env = os.environ.copy()
    test_env["PATH"] = f"{bin_dir}:{test_env.get('PATH', '')}"

    stdin_payload = "first line\nsecond line\nthird line with special chars: $*!@\n"
    result = subprocess.run(
        [str(script_path), "sh", "-s"],
        input=f"cat <<'EOF'\n{stdin_payload}EOF\n",
        env=test_env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert stdin_payload in result.stdout


def test_container_bridge_does_not_invoke_blyte_even_when_on_path(tmp_path: Path) -> None:
    """Verify blyte on PATH is never invoked by the agy container bridge."""
    driver = AgyCliDriver(cli_path=sys.executable)
    container = FakeContainer("cnt-routed-77")
    driver._setup_container_bridge(workspace_path=tmp_path, container=container)

    script_path = tmp_path / "run-in-container"
    bin_dir = tmp_path / "bin"
    _create_fake_docker(bin_dir)
    log_file = tmp_path / "blyte.log"
    _create_fake_blyte(bin_dir, log_file)

    test_env = os.environ.copy()
    test_env["PATH"] = f"{bin_dir}:{test_env.get('PATH', '')}"

    result = subprocess.run(
        [str(script_path), "echo", "executed inside container"],
        env=test_env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "executed inside container" in result.stdout.strip()
    assert not log_file.exists()

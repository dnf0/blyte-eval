"""Driver for running evaluation tasks against the pi coding agent CLI (`pi`).

Executes agent turns using pi's non-interactive `--mode json -p` streaming output,
enforcing wall-clock timeouts and mid-stream cost caps while providing a plain
docker exec workspace bridge script (`run-in-container`).
"""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import queue
import shutil
import stat
import subprocess
import threading
import time
from typing import Any, Optional, TypeGuard

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.adapters.base import AgentDriver, DriverTelemetry
from lab.engine.drivers.agy_cli import (
    CONTAINER_GUIDANCE_TEMPLATE,
    _terminate_process,
)
from lab.engine.pricing import estimate_cost_usd, read_max_cost

logger = logging.getLogger("blyte_eval.drivers.pi_cli")

DEFAULT_MODEL = "gemini-4-neon-high"
DEFAULT_ENV_FILE = Path.home() / ".config" / "blyte" / "env"

_PI_EFFORT_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("-minimal", "minimal"),
    ("-medium", "medium"),
    ("-xhigh", "xhigh"),
    ("-high", "high"),
    ("-low", "low"),
    ("-max", "xhigh"),
    ("-off", "off"),
)

_PROVIDER_ALIASES: dict[str, str] = {
    "vertex": "google",
    "google-vertex": "google",
    "google": "google",
    "anthropic": "anthropic",
    "openai": "openai",
    "deepseek": "deepseek",
}


class PiCliDriverError(RuntimeError):
    """Raised when the pi driver cannot be configured or invoked."""


def _is_valid_number(value: Any) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _infer_provider(model_id: str) -> str:
    lower = model_id.lower()
    if lower.startswith("gemini"):
        return "google"
    if lower.startswith("claude"):
        return "anthropic"
    if lower.startswith(("gpt", "o1", "o3", "o4", "codex")):
        return "openai"
    if lower.startswith("deepseek"):
        return "deepseek"
    return "google"


def parse_pi_model(model: str) -> tuple[str, str, Optional[str]]:
    """Parse a model string into `(provider, model_id, thinking_level)` for `pi`."""
    raw = model.strip()
    explicit_provider: Optional[str] = None
    if "/" in raw:
        prefix, rest = raw.split("/", 1)
        explicit_provider = _PROVIDER_ALIASES.get(prefix.strip().lower(), prefix.strip().lower())
        model_part = rest.strip()
    else:
        model_part = raw

    thinking_level: Optional[str] = None
    lower_model = model_part.lower()
    for suffix, mapped_level in _PI_EFFORT_SUFFIXES:
        if lower_model.endswith(suffix) and len(model_part) > len(suffix):
            model_part = model_part[: -len(suffix)]
            thinking_level = mapped_level
            break

    provider = explicit_provider or _infer_provider(model_part)
    return provider, model_part, thinking_level


def _load_fallback_env(
    base_env: dict[str, str],
    env_file: Optional[Path] = None,
) -> dict[str, str]:
    """Load fallback env vars from `~/.config/blyte/env` without overriding explicit vars."""
    merged = dict(base_env)
    path = env_file if env_file is not None else DEFAULT_ENV_FILE
    if path.is_file():
        try:
            for raw_line in path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                if key and key not in merged:
                    merged[key] = value
        except OSError as exc:
            logger.warning("Could not read fallback env file %s: %s", path, exc)
    return merged


def _build_run_env(
    extra_env: dict[str, str],
    env_file: Optional[Path] = None,
) -> dict[str, str]:
    """Build subprocess environment with `~/.config/blyte/env` fallback and Gemini key aliasing."""
    run_env = _load_fallback_env(dict(os.environ), env_file=env_file)
    run_env.update(extra_env)
    if not run_env.get("GEMINI_API_KEY") and run_env.get("GOOGLE_API_KEY"):
        run_env["GEMINI_API_KEY"] = run_env["GOOGLE_API_KEY"]
    return run_env


def _resolve_pi_binary(candidate: Optional[str] = None) -> str:
    """Locate and validate the `pi` executable via explicit path, `PI_BIN`, or PATH."""
    if candidate:
        path = Path(candidate)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise PiCliDriverError(f"Specified pi binary is not an executable file: {candidate}")
        return str(path)

    env_bin = os.environ.get("PI_BIN")
    if env_bin:
        path = Path(env_bin)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise PiCliDriverError(f"PI_BIN is not an executable file: {env_bin}")
        return str(path)

    which_pi = shutil.which("pi")
    if which_pi and os.access(which_pi, os.X_OK):
        return which_pi

    raise PiCliDriverError(
        "Could not locate an executable `pi` binary. Install `@earendil-works/pi-coding-agent` "
        "on PATH, set PI_BIN, or pass cli_path=."
    )


def _setup_container_bridge(workspace_path: Path, container: Any) -> None:
    """Create a plain `./run-in-container` docker exec bridge script in workspace."""
    container_id = getattr(container, "id", None) or getattr(container, "name", str(container))
    script_path = workspace_path / "run-in-container"
    script_content = (
        "#!/usr/bin/env bash\n"
        "set -o pipefail\n"
        f'exec docker exec -i -w /app "{container_id}" "$@"\n'
    )
    script_path.write_text(script_content, encoding="utf-8")
    current_mode = script_path.stat().st_mode
    script_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class _PiStreamAccumulator:
    """Incrementally parses `pi --mode json` NDJSON events and computes token usage and cost."""

    def __init__(self, model_id: str, initial_conversation_id: Optional[str] = None) -> None:
        self.model_id = model_id
        self.conversation_id = initial_conversation_id
        self.event_count = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.cache_write_tokens = 0
        self.thinking_tokens = 0
        self.tool_exec_starts = 0
        self.tool_call_blocks = 0
        self.last_assistant_text = ""
        self.text_fragments: list[str] = []
        self.stream_error: Optional[str] = None

    def _accumulate_usage(self, usage: dict[str, Any]) -> None:
        input_tok = int(usage.get("input", 0) or 0)
        output_tok = int(usage.get("output", 0) or 0)
        cache_read = int(usage.get("cacheRead", 0) or 0)
        cache_write = int(usage.get("cacheWrite", 0) or 0)
        reasoning = int(usage.get("reasoning", 0) or 0)
        total_raw = usage.get("totalTokens")

        non_thinking_output = output_tok
        if reasoning > 0 and output_tok >= reasoning and _is_valid_number(total_raw):
            total_tokens = int(total_raw)
            if total_tokens in (
                input_tok + output_tok + cache_read + cache_write,
                input_tok + output_tok,
            ):
                non_thinking_output = output_tok - reasoning

        self.input_tokens += input_tok
        self.output_tokens += non_thinking_output
        self.cached_input_tokens += cache_read
        self.cache_write_tokens += cache_write
        self.thinking_tokens += reasoning

    def feed(self, event: dict[str, Any]) -> None:
        self.event_count += 1
        event_type = str(event.get("type") or "")

        session_id = event.get("sessionId") or event.get("session_id")
        if isinstance(session_id, str) and session_id:
            self.conversation_id = session_id

        if event_type == "tool_execution_start":
            self.tool_exec_starts += 1
            return

        if event_type == "error":
            err = event.get("error") or event.get("message") or "pi stream error"
            self.stream_error = str(err)
            return

        if event_type != "message_end":
            return

        message = event.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return

        usage = message.get("usage")
        if isinstance(usage, dict):
            self._accumulate_usage(usage)

        content = message.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif block_type == "toolCall":
                    self.tool_call_blocks += 1
            joined = "".join(parts)
            if joined:
                self.last_assistant_text = joined
                self.text_fragments.append(joined)

        stop_reason = message.get("stopReason")
        error_msg = message.get("errorMessage")
        if stop_reason == "error" or error_msg:
            self.stream_error = str(error_msg or "assistant message failed")

    @property
    def tool_calls(self) -> int:
        return self.tool_exec_starts if self.tool_exec_starts > 0 else self.tool_call_blocks

    def current_cost_usd(self) -> float:
        return estimate_cost_usd(
            self.model_id,
            input_tokens=self.input_tokens + self.cache_write_tokens,
            output_tokens=self.output_tokens,
            cached_tokens=self.cached_input_tokens,
            thinking_tokens=self.thinking_tokens,
        )

    def response_text(self) -> str:
        if self.last_assistant_text:
            return self.last_assistant_text
        return "".join(self.text_fragments)


class PiCliDriver(AgentDriver):
    """Driver executing agent sessions via `@earendil-works/pi-coding-agent` (`pi`)."""

    harness_name: str = "pi"
    provides_isolated_execution: bool = False

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        cli_path: Optional[str] = None,
        extra_args: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
        container_exec: bool = True,
        env_file: Optional[Path] = None,
    ) -> None:
        """Initialize the pi driver with resolved binary and parsed provider/model/thinking."""
        self.model = model
        self.provider, self.model_id, self.thinking_level = parse_pi_model(model)
        self.cli_path = _resolve_pi_binary(cli_path)
        self.extra_args = list(extra_args) if extra_args else []
        self.env = dict(env) if env else {}
        self.container_exec = container_exec
        self.env_file = env_file

    def _setup_container_bridge(self, workspace_path: Path, container: Any) -> None:
        """Write plain `./run-in-container` docker exec bridge script into workspace."""
        _setup_container_bridge(workspace_path, container)

    def _build_command(self, prompt: str) -> list[str]:
        """Construct the argv list for the `pi` headless JSON invocation."""
        cmd = [
            self.cli_path,
            "--provider",
            self.provider,
            "--model",
            self.model_id,
        ]
        if self.thinking_level:
            cmd.extend(["--thinking", self.thinking_level])
        cmd.extend(
            [
                "--mode",
                "json",
                "-p",
                "--no-session",
                "--no-extensions",
                "--no-skills",
                "--no-prompt-templates",
                "--no-themes",
                "--no-context-files",
                "--offline",
            ]
        )
        if self.extra_args:
            cmd.extend(self.extra_args)
        cmd.append(prompt)
        return cmd

    def _build_metrics(
        self,
        acc: _PiStreamAccumulator,
        *,
        clean_exit: bool,
        cost_capped: bool = False,
        timed_out: bool = False,
    ) -> dict[str, Any]:
        metrics: dict[str, Any] = {
            "harness": self.harness_name,
            "provider": self.provider,
            "model_id": self.model_id,
            "cached_input_tokens": acc.cached_input_tokens,
            "thinking_tokens": acc.thinking_tokens,
            "cache_write_tokens": acc.cache_write_tokens,
            "tool_calls": acc.tool_calls,
            "cost_capped": cost_capped,
            "clean_exit": clean_exit,
        }
        if timed_out:
            metrics["timed_out"] = True
        return metrics

    def run(
        self,
        task: TaskSpec,
        workspace_path: Path,
        prompt_override: Optional[str] = None,
        conversation_id: Optional[str] = None,
        timeout_sec: float = 3600.0,
        container: Any = None,
    ) -> DriverTelemetry:
        """Execute a single agent turn using `pi` with streaming telemetry and hard caps."""
        start_time = time.monotonic()
        deadline = start_time + timeout_sec
        prompt = prompt_override or task.instruction
        max_cost = read_max_cost()

        if container is not None and self.container_exec:
            self._setup_container_bridge(workspace_path, container)
            prompt = f"{CONTAINER_GUIDANCE_TEMPLATE}\n{prompt}"

        cmd = self._build_command(prompt)
        run_env = _build_run_env(self.env, env_file=self.env_file)

        logger.info(
            "Executing pi turn (provider=%s, model=%s, thinking=%s, timeout=%.1fs)",
            self.provider,
            self.model_id,
            self.thinking_level,
            timeout_sec,
        )

        acc = _PiStreamAccumulator(self.model_id, initial_conversation_id=conversation_id)

        try:
            process = subprocess.Popen(
                cmd,
                cwd=str(workspace_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=run_env,
            )
        except Exception as exc:
            elapsed = time.monotonic() - start_time
            logger.error("Failed to invoke pi: %s", exc)
            return DriverTelemetry(
                success=False,
                raw_response="",
                duration_seconds=elapsed,
                error_message=f"Driver execution failed: {exc}",
                conversation_id=conversation_id,
                metrics=self._build_metrics(acc, clean_exit=False),
            )

        line_queue: queue.Queue[Optional[str]] = queue.Queue()
        stderr_chunks: list[str] = []

        def _read_stdout() -> None:
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    line_queue.put(line)
            finally:
                line_queue.put(None)

        def _read_stderr() -> None:
            assert process.stderr is not None
            stderr_chunks.append(process.stderr.read())

        stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        stdout_thread.start()
        stderr_thread.start()

        raw_lines: list[str] = []
        timed_out = False
        cost_capped = False
        eof = False

        while not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = line_queue.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if line is None:
                eof = True
                break
            raw_lines.append(line)
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                acc.feed(parsed)
                if max_cost is not None and acc.current_cost_usd() >= max_cost:
                    cost_capped = True
                    break

        if timed_out or cost_capped:
            _terminate_process(process)
        else:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process(process)

        stdout_thread.join(timeout=2.0)
        stderr_thread.join(timeout=2.0)

        while True:
            try:
                extra_line = line_queue.get_nowait()
            except queue.Empty:
                break
            if extra_line is None:
                break
            raw_lines.append(extra_line)
            stripped = extra_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                acc.feed(parsed)

        stdout = "".join(raw_lines)
        stderr = "".join(stderr_chunks)
        elapsed = time.monotonic() - start_time

        if acc.event_count == 0 and stdout.strip():
            try:
                fallback = json.loads(stdout)
                if isinstance(fallback, dict):
                    acc.feed(fallback)
            except json.JSONDecodeError:
                pass

        cost_usd = acc.current_cost_usd()
        response_text = acc.response_text()

        if cost_capped:
            logger.warning(
                "pi turn reached max cost cap ($%.4f >= $%.4f)",
                cost_usd,
                max_cost or 0.0,
            )
            return DriverTelemetry(
                success=False,
                raw_response=response_text or stdout,
                duration_seconds=elapsed,
                input_tokens=acc.input_tokens,
                output_tokens=acc.output_tokens,
                cached_input_tokens=acc.cached_input_tokens,
                thinking_tokens=acc.thinking_tokens,
                cost_usd=cost_usd,
                conversation_id=acc.conversation_id,
                error_message=(
                    f"pi turn exceeded max cost cap (${cost_usd:.4f} >= ${max_cost:.4f})"
                ),
                metrics=self._build_metrics(acc, clean_exit=False, cost_capped=True),
            )

        if timed_out:
            logger.warning("pi turn exceeded timeout of %.1fs", timeout_sec)
            return DriverTelemetry(
                success=False,
                raw_response=response_text or stdout,
                duration_seconds=elapsed,
                input_tokens=acc.input_tokens,
                output_tokens=acc.output_tokens,
                cached_input_tokens=acc.cached_input_tokens,
                thinking_tokens=acc.thinking_tokens,
                cost_usd=cost_usd,
                conversation_id=acc.conversation_id,
                error_message=f"pi turn exceeded timeout of {timeout_sec:.1f}s",
                metrics=self._build_metrics(acc, clean_exit=False, timed_out=True),
            )

        if process.returncode != 0:
            err_msg = (stderr or stdout or "").strip()
            logger.warning("pi process exited with code %d: %s", process.returncode, err_msg)
            return DriverTelemetry(
                success=False,
                raw_response=response_text or stdout,
                duration_seconds=elapsed,
                input_tokens=acc.input_tokens,
                output_tokens=acc.output_tokens,
                cached_input_tokens=acc.cached_input_tokens,
                thinking_tokens=acc.thinking_tokens,
                cost_usd=cost_usd,
                conversation_id=acc.conversation_id,
                error_message=f"pi exited {process.returncode}: {err_msg}",
                metrics=self._build_metrics(acc, clean_exit=False),
            )

        if acc.event_count == 0:
            logger.warning("Failed to parse pi JSON output")
            return DriverTelemetry(
                success=False,
                raw_response=stdout,
                duration_seconds=elapsed,
                error_message="Could not parse pi output as JSON",
                conversation_id=conversation_id,
                metrics=self._build_metrics(acc, clean_exit=False),
            )

        success = acc.stream_error is None
        return DriverTelemetry(
            success=success,
            raw_response=response_text,
            duration_seconds=elapsed,
            input_tokens=acc.input_tokens,
            output_tokens=acc.output_tokens,
            cached_input_tokens=acc.cached_input_tokens,
            thinking_tokens=acc.thinking_tokens,
            cost_usd=cost_usd,
            conversation_id=acc.conversation_id,
            error_message=acc.stream_error,
            metrics=self._build_metrics(acc, clean_exit=True, cost_capped=False),
        )

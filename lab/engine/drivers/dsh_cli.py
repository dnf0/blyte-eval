"""Driver for running evaluation tasks against the DeepSeek shell agent CLI (`dsh`).

Executes agent turns using `dsh --profile headless --json` with an ephemeral
`DSH_HOME` and temporary YAML patch config, enforcing wall-clock timeouts and
mid-stream cost caps while providing a plain docker exec workspace bridge
script (`run-in-container`).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Optional

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.adapters.base import AgentDriver, DriverTelemetry
from lab.engine.drivers.agy_cli import (
    CONTAINER_GUIDANCE_TEMPLATE,
    _terminate_process,
)
from lab.engine.drivers.pi_cli import (
    _build_run_env,
    _infer_provider,
    _setup_container_bridge,
)
from lab.engine.pricing import estimate_cost_usd, read_max_cost

logger = logging.getLogger("blyte_eval.drivers.dsh_cli")

DEFAULT_MODEL = "gemini-4-neon-high"

_DSH_EFFORT_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("-minimal", "minimal"),
    ("-medium", "medium"),
    ("-xhigh", "xhigh"),
    ("-high", "high"),
    ("-low", "low"),
    ("-max", "max"),
    ("-off", "off"),
)

_PROVIDER_ROUTES: dict[str, tuple[str, str]] = {
    "vertex": ("google", "GEMINI_API_KEY"),
    "google-vertex": ("google", "GEMINI_API_KEY"),
    "google": ("google", "GEMINI_API_KEY"),
    "anthropic": ("anthropic", "ANTHROPIC_API_KEY"),
    "openai": ("openai", "OPENAI_API_KEY"),
    "deepseek": ("deepseek", "DEEPSEEK_API_KEY"),
}

_TOOL_EVENT_TYPES = frozenset(
    {
        "tool_call",
        "tool_use",
        "tool_start",
        "tool_execution_start",
    }
)

_TOOL_STATUS_PHASES = frozenset(
    {
        "tool_call",
        "tool_start",
        "tool_execution_start",
    }
)


class DshCliDriverError(RuntimeError):
    """Raised when the dsh driver cannot be configured or invoked."""


def parse_dsh_model(model: str) -> tuple[str, str, Optional[str], str]:
    """Parse a model string into `(provider, model_id, reasoning_effort, api_key_env)`."""
    raw = model.strip()
    explicit_prefix: Optional[str] = None
    if "/" in raw:
        prefix, rest = raw.split("/", 1)
        explicit_prefix = prefix.strip().lower()
        model_part = rest.strip()
    else:
        model_part = raw

    reasoning_effort: Optional[str] = None
    lower_model = model_part.lower()
    for suffix, mapped_effort in _DSH_EFFORT_SUFFIXES:
        if lower_model.endswith(suffix) and len(model_part) > len(suffix):
            model_part = model_part[: -len(suffix)]
            reasoning_effort = mapped_effort
            break

    provider_key = explicit_prefix or _infer_provider(model_part)
    if provider_key in _PROVIDER_ROUTES:
        provider, api_key_env = _PROVIDER_ROUTES[provider_key]
    else:
        provider = provider_key
        api_key_env = f"{provider_key.upper().replace('-', '_')}_API_KEY"
    return provider, model_part, reasoning_effort, api_key_env


def _yaml_scalar(value: str) -> str:
    if any(ch in value for ch in (":", "#", "\n", "\r", "'", '"')) or value != value.strip():
        return json.dumps(value)
    return value


def build_dsh_patch_yaml(
    provider: str,
    model_id: str,
    api_key_env: str,
    reasoning_effort: Optional[str] = None,
) -> str:
    """Render the temporary YAML patch configuration for headless `dsh` execution."""
    lines = [
        "- id: llm-pi-ai",
        "  config:",
        "    providers:",
        f"      {_yaml_scalar(provider)}:",
        f"        apiKeyEnv: {_yaml_scalar(api_key_env)}",
        "- id: agent-default-model",
        "  config:",
        f"    provider: {_yaml_scalar(provider)}",
        f"    model: {_yaml_scalar(model_id)}",
    ]
    if reasoning_effort:
        lines.append(f"    reasoningEffort: {_yaml_scalar(reasoning_effort)}")
    lines.extend(
        [
            "- id: session-title-llm",
            "  disabled: true",
            "- id: session-telemetry-otel",
            "  disabled: true",
            "",
        ]
    )
    return "\n".join(lines)


def _resolve_dsh_binary(candidate: Optional[str] = None) -> str:
    """Locate and validate the `dsh` executable via explicit path, `DSH_BIN`, or PATH."""
    if candidate:
        path = Path(candidate)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise DshCliDriverError(f"Specified dsh binary is not an executable file: {candidate}")
        return str(path)

    env_bin = os.environ.get("DSH_BIN")
    if env_bin:
        path = Path(env_bin)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise DshCliDriverError(f"DSH_BIN is not an executable file: {env_bin}")
        return str(path)

    which_dsh = shutil.which("dsh")
    if which_dsh and os.access(which_dsh, os.X_OK):
        return which_dsh

    raise DshCliDriverError(
        "Could not locate an executable `dsh` binary. Install `@deepseek-ai/dsh` "
        "on PATH, set DSH_BIN, or pass cli_path=."
    )


class _DshStreamAccumulator:
    """Incrementally parses `dsh --json` NDJSON events and computes token usage and cost."""

    def __init__(self, model_id: str, initial_conversation_id: Optional[str] = None) -> None:
        self.model_id = model_id
        self.conversation_id = initial_conversation_id
        self.event_count = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_input_tokens = 0
        self.cache_write_tokens = 0
        self.tool_calls = 0
        self.text_fragments: list[str] = []
        self.final_event: Optional[dict[str, Any]] = None
        self.final_text: Optional[str] = None
        self.final_reason_kind: Optional[str] = None
        self.final_reason_message: Optional[str] = None
        self.stream_error: Optional[str] = None

    def feed(self, event: dict[str, Any]) -> None:
        self.event_count += 1
        event_type = str(event.get("type") or "")

        session_id = event.get("sessionId") or event.get("session_id")
        if isinstance(session_id, str) and session_id:
            self.conversation_id = session_id

        if event_type in _TOOL_EVENT_TYPES:
            self.tool_calls += 1
            return

        if event_type == "status":
            phase = str(event.get("phase") or "")
            if phase in _TOOL_STATUS_PHASES:
                self.tool_calls += 1
                return
            if phase == "step_end":
                usage = event.get("usage")
                if isinstance(usage, dict):
                    self.input_tokens += int(usage.get("inputTokens", 0) or 0)
                    self.output_tokens += int(usage.get("outputTokens", 0) or 0)
                    self.cached_input_tokens += int(usage.get("cacheReadTokens", 0) or 0)
                    self.cache_write_tokens += int(usage.get("cacheWriteTokens", 0) or 0)
            return

        if event_type == "text":
            text = event.get("text")
            if isinstance(text, str):
                self.text_fragments.append(text)
            return

        if event_type == "final":
            self.final_event = event
            text = event.get("text")
            if isinstance(text, str):
                self.final_text = text
            reason = event.get("reason")
            if isinstance(reason, dict):
                kind = reason.get("kind")
                if kind is not None:
                    self.final_reason_kind = str(kind)
                msg = reason.get("message") or reason.get("error")
                if msg is not None:
                    self.final_reason_message = str(msg)
            return

        if event_type == "error":
            err = event.get("message") or event.get("error") or "dsh stream error"
            self.stream_error = str(err)

    def current_cost_usd(self) -> float:
        return estimate_cost_usd(
            self.model_id,
            input_tokens=self.input_tokens + self.cache_write_tokens,
            output_tokens=self.output_tokens,
            cached_tokens=self.cached_input_tokens,
            thinking_tokens=0,
        )

    def response_text(self) -> str:
        if self.final_text:
            return self.final_text
        return "".join(self.text_fragments)


class DshCliDriver(AgentDriver):
    """Driver executing agent sessions via `@deepseek-ai/dsh` (`dsh`)."""

    harness_name: str = "dsh"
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
        """Initialize the dsh driver with resolved binary and parsed provider/model/effort."""
        self.model = model
        (
            self.provider,
            self.model_id,
            self.reasoning_effort,
            self.api_key_env,
        ) = parse_dsh_model(model)
        self.cli_path = _resolve_dsh_binary(cli_path)
        self.extra_args = list(extra_args) if extra_args else []
        self.env = dict(env) if env else {}
        self.container_exec = container_exec
        self.env_file = env_file

    def _setup_container_bridge(self, workspace_path: Path, container: Any) -> None:
        """Write plain `./run-in-container` docker exec bridge script into workspace."""
        _setup_container_bridge(workspace_path, container)

    def _build_patch_yaml(self) -> str:
        """Build the YAML patch file content for this driver's provider and model."""
        return build_dsh_patch_yaml(
            provider=self.provider,
            model_id=self.model_id,
            api_key_env=self.api_key_env,
            reasoning_effort=self.reasoning_effort,
        )

    def _build_command(self, patch_path: Path, prompt: str) -> list[str]:
        """Construct the argv list for the headless `dsh --json` invocation."""
        cmd = [
            self.cli_path,
            "--profile",
            "headless",
            "--patch",
            str(patch_path),
            "--json",
            "--permission-mode",
            "danger-full-access",
            "--approval-policy",
            "never",
        ]
        if self.extra_args:
            cmd.extend(self.extra_args)
        cmd.append(prompt)
        return cmd

    def _build_metrics(
        self,
        acc: _DshStreamAccumulator,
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
            "thinking_tokens": 0,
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
        """Execute a single agent turn using `dsh` in an isolated temp `DSH_HOME`."""
        start_time = time.monotonic()
        deadline = start_time + timeout_sec
        prompt = prompt_override or task.instruction
        max_cost = read_max_cost()

        if container is not None and self.container_exec:
            self._setup_container_bridge(workspace_path, container)
            prompt = f"{CONTAINER_GUIDANCE_TEMPLATE}\n{prompt}"

        dsh_home = Path(tempfile.mkdtemp(prefix="dsh-home-"))
        patch_fd, patch_name = tempfile.mkstemp(prefix="dsh-patch-", suffix=".yml")
        patch_path = Path(patch_name)

        try:
            with os.fdopen(patch_fd, "w", encoding="utf-8") as fh:
                fh.write(self._build_patch_yaml())

            cmd = self._build_command(patch_path, prompt)
            run_env = _build_run_env(self.env, env_file=self.env_file)
            run_env["DSH_HOME"] = str(dsh_home)
            run_env["DSH_TELEMETRY_MODE"] = "DISABLED"
            run_env["DSH_TELEMETRY_DISABLED"] = "1"

            logger.info(
                "Executing dsh turn (provider=%s, model=%s, effort=%s, timeout=%.1fs)",
                self.provider,
                self.model_id,
                self.reasoning_effort,
                timeout_sec,
            )

            acc = _DshStreamAccumulator(self.model_id, initial_conversation_id=conversation_id)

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
                logger.error("Failed to invoke dsh: %s", exc)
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
                    "dsh turn reached max cost cap ($%.4f >= $%.4f)",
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
                    thinking_tokens=0,
                    cost_usd=cost_usd,
                    conversation_id=acc.conversation_id,
                    error_message=(
                        f"dsh turn exceeded max cost cap (${cost_usd:.4f} >= ${max_cost:.4f})"
                    ),
                    metrics=self._build_metrics(acc, clean_exit=False, cost_capped=True),
                )

            if timed_out:
                logger.warning("dsh turn exceeded timeout of %.1fs", timeout_sec)
                return DriverTelemetry(
                    success=False,
                    raw_response=response_text or stdout,
                    duration_seconds=elapsed,
                    input_tokens=acc.input_tokens,
                    output_tokens=acc.output_tokens,
                    cached_input_tokens=acc.cached_input_tokens,
                    thinking_tokens=0,
                    cost_usd=cost_usd,
                    conversation_id=acc.conversation_id,
                    error_message=f"dsh turn exceeded timeout of {timeout_sec:.1f}s",
                    metrics=self._build_metrics(acc, clean_exit=False, timed_out=True),
                )

            if process.returncode != 0:
                err_msg = (stderr or stdout or "").strip()
                logger.warning("dsh process exited with code %d: %s", process.returncode, err_msg)
                return DriverTelemetry(
                    success=False,
                    raw_response=response_text or stdout,
                    duration_seconds=elapsed,
                    input_tokens=acc.input_tokens,
                    output_tokens=acc.output_tokens,
                    cached_input_tokens=acc.cached_input_tokens,
                    thinking_tokens=0,
                    cost_usd=cost_usd,
                    conversation_id=acc.conversation_id,
                    error_message=f"dsh exited {process.returncode}: {err_msg}",
                    metrics=self._build_metrics(acc, clean_exit=False),
                )

            if acc.event_count == 0:
                logger.warning("Failed to parse dsh JSON output")
                return DriverTelemetry(
                    success=False,
                    raw_response=stdout,
                    duration_seconds=elapsed,
                    error_message="Could not parse dsh output as JSON",
                    conversation_id=conversation_id,
                    metrics=self._build_metrics(acc, clean_exit=False),
                )

            reason_ok = (
                acc.final_event is None
                or acc.final_reason_kind is None
                or acc.final_reason_kind == "completed"
            )
            success = reason_ok and acc.stream_error is None
            error_message: Optional[str] = None
            if not success:
                error_message = (
                    acc.stream_error
                    or acc.final_reason_message
                    or f"dsh exited with reason {acc.final_reason_kind}"
                )

            return DriverTelemetry(
                success=success,
                raw_response=response_text,
                duration_seconds=elapsed,
                input_tokens=acc.input_tokens,
                output_tokens=acc.output_tokens,
                cached_input_tokens=acc.cached_input_tokens,
                thinking_tokens=0,
                cost_usd=cost_usd,
                conversation_id=acc.conversation_id,
                error_message=error_message,
                metrics=self._build_metrics(acc, clean_exit=True, cost_capped=False),
            )
        finally:
            shutil.rmtree(dsh_home, ignore_errors=True)
            try:
                patch_path.unlink(missing_ok=True)
            except OSError:
                pass
